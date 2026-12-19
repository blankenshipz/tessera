"""Zero-settlement reconciliation of a Salad grant that provably claimed no provider effect.

A leased and packaged Salad operation cannot use the Kubernetes never-submitted
attestations, and an ordinary reconcile needs a confirmed-terminated observation. This
store closes the narrow case in between (ADR 0038 amendment): the grant was cancelled,
exactly one ``kubernetes-job-v1`` operation exists, control holds no ``salad_proxy.claim``
for a create or start of that operation (other than one the trusted server's own use-time
recheck refused before any provider call, recorded or, for a build before that record, shown by
a bare pre-call refusal receipt with no group identity or allocation), and no route of the
operation still wants to run or has a create or start effect, other than one the trusted server
refused at its use-time admission (ADR 0205 and its amendment). Control writes the claim before
any call to the provider, so no claim means no provider mutation can have happened.
It never infers a stop.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from pydantic import ValidationError

from .execution import ExecutionStore, reconcile_grant_row
from .execution_models import ExecutionRequest, Revision
from .salad_precreate import sent_launch_effects, unrecorded_refusal_unsent
from .store import Conflict, StoreError, canonical_digest, utc_now

ADAPTER = "kubernetes-job-v1"
PROOF = "no_create_or_start_claim"

# Why a grant is not provably unclaimed (closed values). ``create_claimed`` and
# ``route_effect`` are claims of a provider effect; the others are unknown claim states.
REFUSALS = {
    "operation_count": "Exactly one Salad operation is required for this grant.",
    "create_claimed": "A provider create or start was claimed; evidence is required.",
    "route_effect": "A route of this operation still has a run or effect.",
    "route_wants_run": "A route of this operation still has a run or effect.",
}
CLAIMS = frozenset({"create_claimed", "route_effect"})


def operation_floor(connection: sqlite3.Connection, org_id: str, operation_id: str) -> int:
    """Lowest event cursor at which a record of this operation can exist (0: unknown).

    A route state or provider claim of an operation needs the operation's runtime package, and
    ``execution.package_prepared`` is written in the same transaction as that package row, so
    no state or claim of the operation has a lower cursor than the earliest such event. With
    no such event the whole log must be read (0), so a missing event never narrows a proof."""
    row = connection.execute(
        """SELECT MIN(cursor) AS floor FROM events WHERE org_id=?
        AND event_type='execution.package_prepared'
        AND json_extract(payload_json,'$.operation_id')=?""",
        (org_id, operation_id),
    ).fetchone()
    return int(row["floor"] or 0)


def create_claimed(
    connection: sqlite3.Connection,
    org_id: str,
    operation_id: str | None,
    *,
    floor: int | None = None,
) -> bool:
    """True when control holds a provider create or start claim for the operation.

    The one reading of a ``salad_proxy.claim`` for an operation: control writes the claim in
    the same transaction as the intent to call the provider (ADR 0038 amendment). A claim the
    trusted server's own use-time recheck refused before any provider call is not a claim of a
    provider effect: either the server recorded it (``salad_proxy.claim_refused`` for the same
    nonce and route, ADR 0205 amendment), or a build before that record existed refused a
    create whose route and receipt show no sign of a provider call
    (``_unrecorded_refusal``, q-2704 follow-up). Every other claim is."""
    if operation_id is None:
        return False
    if floor is None:
        floor = operation_floor(connection, org_id, operation_id)
    rows = connection.execute(
        """SELECT json_extract(claim.payload_json,'$.nonce') AS nonce,
        json_extract(claim.payload_json,'$.route_id') AS route_id,
        json_extract(claim.payload_json,'$.action') AS action
        FROM events AS claim WHERE claim.org_id=?
        AND claim.event_type='salad_proxy.claim' AND claim.cursor>=?
        AND json_extract(claim.payload_json,'$.operation_id')=?
        AND json_extract(claim.payload_json,'$.action') IN ('create','start')
        AND NOT EXISTS (
            SELECT 1 FROM events AS refused WHERE refused.org_id=claim.org_id
            AND refused.event_type='salad_proxy.claim_refused'
            AND json_extract(refused.payload_json,'$.nonce')
                = json_extract(claim.payload_json,'$.nonce')
            AND json_extract(refused.payload_json,'$.route_id')
                = json_extract(claim.payload_json,'$.route_id')
            AND json_extract(refused.payload_json,'$.operation_id')
                = json_extract(claim.payload_json,'$.operation_id')
        )""",
        (org_id, floor, operation_id),
    ).fetchall()
    return any(not _unrecorded_refusal(connection, org_id, operation_id, row) for row in rows)


def _unrecorded_refusal(
    connection: sqlite3.Connection, org_id: str, operation_id: str, claim: sqlite3.Row
) -> bool:
    """True when a create claim with no ``claim_refused`` record provably made no provider call.

    The operation names no provider id, and the claimed route's newest state (same org and
    operation) holds the claimed create as its only launch effect with only the trusted
    server's bare pre-call ``admission_denied`` receipt and no group identity or allocation
    anywhere (``salad_precreate.unrecorded_refusal_unsent``). Fail closed otherwise."""
    if claim["action"] != "create" or not claim["nonce"] or not claim["route_id"]:
        return False
    operation = connection.execute(
        "SELECT provider_id FROM external_operations WHERE operation_id=? AND org_id=?",
        (operation_id, org_id),
    ).fetchone()
    if operation is None or operation["provider_id"] is not None:
        return False
    row = connection.execute(
        """SELECT payload_json FROM events WHERE org_id=?
        AND event_type='remote_execution.state' AND json_extract(payload_json,'$.id')=?
        ORDER BY cursor DESC LIMIT 1""",
        (org_id, claim["route_id"]),
    ).fetchone()
    if row is None:
        return False
    state = json.loads(row["payload_json"])
    if (state.get("proposal") or {}).get("operation_id") != operation_id:
        return False
    effects = [e for e in state.get("effects") or [] if e.get("id") == claim["nonce"]]
    return len(effects) == 1 and unrecorded_refusal_unsent(state, effects[0])


def start_refused_unsent(
    connection: sqlite3.Connection, org_id: str, state: dict[str, Any], effect: dict[str, Any]
) -> bool:
    """True when start ``effect`` of the route ``state`` was provably never sent (ADR 0331).

    Both halves of control's one "never sent" reading (ADR 0205 amendment, ADR 0235): its
    receipts have exactly the trusted server's post-claim refusal shape
    (``salad_precreate.server_refused_start``), and the same organization holds the server's
    ``salad_proxy.claim_refused`` record for this nonce, route and ``start`` action, naming
    the same closed window and no provider call. Fail closed otherwise (a missing record, any
    exchange field, another window)."""
    from .salad_precreate import server_refused_start

    window = server_refused_start(state, effect)
    if window is None or not effect.get("id") or not state.get("id"):
        return False
    row = connection.execute(
        """SELECT payload_json FROM events WHERE org_id=?
        AND event_type='salad_proxy.claim_refused'
        AND json_extract(payload_json,'$.nonce')=?
        AND json_extract(payload_json,'$.route_id')=?""",
        (org_id, effect["id"], state["id"]),
    ).fetchone()
    if row is None:
        return False
    refused = json.loads(row[0])
    return (
        refused.get("action") == "start"
        and refused.get("provider_call_made") is False
        and refused.get("detail") == window
    )


def prior_starts_unsent(connection: sqlite3.Connection, org_id: str, state: dict[str, Any]) -> bool:
    """True when the route holds at least one start effect, fewer than
    ``salad_precreate.START_EFFECT_LIMIT``, and every one is provably unsent
    (``start_refused_unsent``): the only case in which control admits another start (ADR 0331)."""
    from .salad_precreate import START_EFFECT_LIMIT

    starts = [e for e in state.get("effects") or [] if e.get("action") == "start"]
    return 0 < len(starts) < START_EFFECT_LIMIT and all(
        start_refused_unsent(connection, org_id, state, e) for e in starts
    )


def sent_starts(
    connection: sqlite3.Connection, org_id: str, state: dict[str, Any]
) -> list[dict[str, Any]]:
    """The route's start effects that are not provably unsent (``start_refused_unsent``)."""
    return [
        e
        for e in state.get("effects") or []
        if e.get("action") == "start" and not start_refused_unsent(connection, org_id, state, e)
    ]


def unclaimed_proof(
    connection: sqlite3.Connection, org_id: str, grant_id: str
) -> tuple[str | None, dict[str, Any]]:
    """``(refusal, proof)``: refusal is None when the grant provably claimed no provider effect.

    A pure read of the operation, claim and route records; it never looks at the grant's
    status, so each caller checks that itself. ``proof`` names the one operation and the
    routes whose newest state was read."""
    operations = connection.execute(
        "SELECT operation_id, adapter_version FROM external_operations WHERE grant_id=?",
        (grant_id,),
    ).fetchall()
    if len(operations) != 1 or operations[0]["adapter_version"] != ADAPTER:
        return "operation_count", {}
    operation_id = operations[0]["operation_id"]
    proof: dict[str, Any] = {"operation_id": operation_id, "route_ids": []}
    floor = operation_floor(connection, org_id, operation_id)
    if create_claimed(connection, org_id, operation_id, floor=floor):
        return "create_claimed", proof
    seen: set[str] = set()
    for row in connection.execute(
        """SELECT payload_json FROM events WHERE org_id=?
        AND event_type='remote_execution.state' AND cursor>=?
        AND json_extract(payload_json,'$.proposal.operation_id')=?
        ORDER BY cursor DESC""",
        (org_id, floor, operation_id),
    ):
        state = json.loads(row["payload_json"])
        if state["id"] in seen:
            continue  # newest state per route only
        seen.add(state["id"])
        if sent_launch_effects(state):
            # A create/start effect the trusted server refused before its use-time claim (and
            # no claim exists for the operation, checked above) was never sent (ADR 0205).
            return "route_effect", proof
        if state.get("desired") == "run":
            return "route_wants_run", proof
    proof["route_ids"] = sorted(seen)
    return None, proof


def guardian_frames(
    connection: sqlite3.Connection, org_id: str, route_ids: list[str]
) -> list[dict[str, Any]]:
    """The guardian billable frames these routes held: ``frame_id`` (the digest the Salad client
    reserves under), the route and the campaign attempt that owns it (None when unknown).
    Informational only; control's frame-release sweep reads its own attempt records."""
    frames: list[dict[str, Any]] = []
    for route_id in route_ids:
        row = connection.execute(
            """SELECT payload_json FROM events WHERE org_id=?
            AND event_type='remote_execution.state' AND json_extract(payload_json,'$.id')=?
            ORDER BY cursor DESC LIMIT 1""",
            (org_id, route_id),
        ).fetchone()
        try:
            digest = json.loads(row["payload_json"]).get("proposal_digest") if row else None
        except (TypeError, ValueError, AttributeError):
            digest = None
        if not isinstance(digest, str) or not digest:
            continue
        owner = connection.execute(
            "SELECT attempt_id FROM campaign_salad_attempts WHERE route_id=? LIMIT 1", (route_id,)
        ).fetchone()
        frames.append(
            {
                "frame_id": canonical_digest([route_id, digest]),
                "attempt_id": None if owner is None else owner["attempt_id"],
                "route_id": route_id,
            }
        )
    return sorted(frames, key=lambda frame: frame["route_id"])


def unclaimed_event(
    grant_id: str,
    proof: dict[str, Any],
    currency: str,
    frames: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The ``execution.grant_reconciled_unclaimed`` payload, for a person or the runner."""
    return {
        "grant_id": grant_id,
        "operation_id": proof["operation_id"],
        "route_ids": proof["route_ids"],
        **({} if frames is None else {"guardian_frames": frames}),
        "proof": PROOF,
        "settlement_cents": 0,
        "currency": currency,
        "provider_termination_inferred": False,
        "operational_only": True,
    }


class ReconcileUnclaimedSalad(ExecutionRequest):
    expected_revision: Revision


class SaladUnclaimedStore(ExecutionStore):
    def reconcile(
        self,
        principal: dict[str, Any],
        grant_id: str,
        key: str,
        digest: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        try:
            payload = ReconcileUnclaimedSalad.model_validate(payload).model_dump(mode="json")
        except ValidationError:
            raise StoreError("Invalid unclaimed Salad reconcile request.") from None
        path = f"/execution-grants/{grant_id}/reconcile-unclaimed-salad"

        def command(
            connection: sqlite3.Connection, actor: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            self._require_human(actor)
            grant = self._grant(connection, actor, grant_id)
            if grant["revision"] != payload["expected_revision"]:
                raise Conflict("Execution grant revision is no longer current.")
            if grant["status"] != "cancel_requested":
                raise Conflict("Only a cancelled Salad grant can be reconciled as unclaimed.")
            refusal, proof = unclaimed_proof(connection, actor["org_id"], grant_id)
            if refusal is not None:
                raise Conflict(REFUSALS[refusal])
            limits = self._limit(connection, actor, grant["project_id"])
            now = utc_now()
            # The shared reconcile accounting (ADR 0048), at zero.
            if (
                reconcile_grant_row(
                    connection, grant, settlement_cents=0, principal_id=actor["id"], now=now
                )
                is None
            ):
                raise Conflict("Execution reservation ledger is inconsistent; authority held.")
            next_revision = grant["revision"] + 1
            updated = dict(grant)
            updated.update(
                status="reconciled",
                revision=next_revision,
                updated_at=now,
                reconciled_at=now,
                reconciled_by_principal_id=actor["id"],
                settlement_cents=0,
            )
            self._event(
                connection,
                actor,
                grant["project_id"],
                grant["task_id"],
                "execution.grant_reconciled_unclaimed",
                next_revision,
                unclaimed_event(
                    grant_id,
                    proof,
                    limits["currency"],
                    guardian_frames(connection, actor["org_id"], proof["route_ids"]),
                ),
            )
            return 200, self._grant_response(connection, updated)

        return self._mutate(principal, key, "POST", path, digest, command)

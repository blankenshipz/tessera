"""Read-only split-lock and attempt split-binding reads an enrolled agent may call.

``GET /split-locks/{lock_id}`` and ``GET /experiment-attempts/{attempt_id}/split-binding``
(``gate_evidence_api``) resolve the caller without the external-agent audience, so an
enrolled agent is refused there. These two routes return the same payloads, read with the
same tenant and project filters (``SplitLockMixin._lock_with_audits`` / ``_admitted_attempt``),
but resolve the caller like the other research reads: a person, or an enrolled agent holding
``experiments:read`` whose destination matches its enrollment. A lock or attempt in another
project is ``not_found``.

Only the instance owner gets a split lock's ``created_by_principal_id`` and each audit's
``overlap_sample`` (the overlapping member keys) from this read; any other reader gets the
lock without those two keys.

Nothing here writes: no idempotency key, no event, no persisted state.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from .external_agent_api import Actor
from .gate_evidence_splits import SplitLockMixin
from .research_api_errors import CodedErrorRoute
from .research_experiment_commands import ResearchExperimentStore
from .route_access import declare_routes
from .store import NotFound, _read_snapshot

router = APIRouter(route_class=CodedErrorRoute)

SPLIT_LOCK_PATH = "/gate-evidence/split-locks/{lock_id}"
SPLIT_BINDING_PATH = "/gate-evidence/experiment-attempts/{attempt_id}/split-binding"


class GateEvidenceReadStore(ResearchExperimentStore):
    def split_lock(self, principal: dict[str, Any], lock_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            with _read_snapshot(connection):
                live = self._actor(connection, principal)
                self._require_reader(connection, live)
                result = SplitLockMixin._lock_with_audits(connection, live, lock_id)
                if not self._is_owner(connection, live):
                    result.pop("created_by_principal_id", None)
                    for audit in result["leakage_audits"]:
                        audit.pop("overlap_sample", None)
                return result
        finally:
            connection.close()

    def attempt_split_binding(self, principal: dict[str, Any], attempt_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            with _read_snapshot(connection):
                live = self._actor(connection, principal)
                self._require_reader(connection, live)
                SplitLockMixin._admitted_attempt(connection, live, attempt_id)
                row = connection.execute(
                    "SELECT * FROM gate_attempt_split_bindings WHERE attempt_id=?",
                    (attempt_id,),
                ).fetchone()
                if row is None:
                    raise NotFound("Attempt split binding was not found.")
                return SplitLockMixin._binding_response(dict(row))
        finally:
            connection.close()


def gate_evidence_reads(request: Request) -> GateEvidenceReadStore:
    return request.app.state.gate_evidence_reads


Reads = Annotated[GateEvidenceReadStore, Depends(gate_evidence_reads)]


@router.get(SPLIT_LOCK_PATH)
def read_split_lock(lock_id: str, actor: Actor, store: Reads) -> dict[str, Any]:
    """Read-only: one split lock in the caller's project with every leakage audit naming it."""
    return store.split_lock(actor, lock_id)


@router.get(SPLIT_BINDING_PATH)
def read_attempt_split_binding(attempt_id: str, actor: Actor, store: Reads) -> dict[str, Any]:
    """Read-only: the split lock (or lock set), seed and metrics an admitted attempt is bound
    to. ``not_found`` when it has no binding or is not in the caller's project."""
    return store.attempt_split_binding(actor, attempt_id)


# Route access (ADR 0202). Each class carries over the permission this router's handlers
# already enforce, as listed in the research tool manifest (``tessera_mcp.tool_manifest``):
# agent reads ``read``, agent proposals ``propose``, owner-signed delegated decisions
# ``decide_delegated``, and the instance owner's decisions ``owner``.
declare_routes(
    router,
    {
        "GET /gate-evidence/experiment-attempts/{attempt_id}/split-binding": "read",
        "GET /gate-evidence/split-locks/{lock_id}": "read",
    },
)

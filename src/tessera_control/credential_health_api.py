"""``GET /credential-health``: expiry state of provider credentials, metadata only.

A human, or an agent with ``provider_trust:read``, may read it; a worker may not. Entries name a
credential by its reference and version and give a state and the seconds remaining. No value is
ever read here: the providers read only a metadata header. ``worker_enrollments`` adds each
registered worker credential of the caller's organization with its renewable expiry, its
seven-day bound and a severity (ADR 0240); ids and times only, never a token.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from . import credential_health, worker_enrollment_health
from .external_agent_api import Actor as ExternalActor
from .external_agents import ExternalAgentStore
from .route_access import declare_routes
from .store import Forbidden, _connect

router = APIRouter()


class CredentialHealthStore(ExternalAgentStore):
    def read(self, principal) -> dict[str, Any]:
        connection = _connect(self.database_path)
        try:
            actor = self._actor(connection, principal)
            if actor["kind"] == "worker":
                raise Forbidden("Workers cannot read credential health.")
            if actor["role"] == "agent":
                self._scope(connection, actor, "provider_trust:read")
            elif actor["role"] != "human":
                raise Forbidden("A human or a provider_trust:read agent is required.")
            now = time.time()
            workers = worker_enrollment_health.summarize(
                worker_enrollment_health.enrollments(
                    connection, actor["org_id"], datetime.fromtimestamp(now, UTC)
                )
            )
        finally:
            connection.close()
        summary = credential_health.summarize(credential_health.collect(now))
        return {
            "checked_at": now,
            "warn_seconds": credential_health.WARN_SECONDS,
            "blocking_states": sorted(credential_health.BLOCKING_STATES),
            **summary,
            "worker_enrollments": workers,
        }


def credential_health_store(request: Request) -> CredentialHealthStore:
    state = request.app.state
    store = getattr(state, "credential_health", None)
    if store is None:
        store = CredentialHealthStore(state.admin.database_path.parent)
        state.credential_health = store
    return store


Health = Annotated[CredentialHealthStore, Depends(credential_health_store)]


@router.get("/credential-health")
def read_credential_health(actor: ExternalActor, store: Health):
    """Per credential: reference, version, expiry, state ('ok'|'warning'|'expired'|'revoked'|
    'version_mismatch'|'unknown') and seconds remaining; ``worker_enrollments``: each registered
    worker credential's expiry, seven-day bound and severity ('ok'|'warning'|'critical'|
    'expired'). Never a value."""
    return store.read(actor)


declare_routes(router, {"GET /credential-health": "read"})

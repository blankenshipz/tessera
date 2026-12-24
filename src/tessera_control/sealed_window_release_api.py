"""``POST /data/sealed-windows/release``: the post-scoring release of a sealed window.

Owner-only and idempotent. ``sealed_window_releases`` holds the rule and the record; refusals
are ``release_not_planned``, ``release_claim_not_final``, ``release_slice_not_spent`` and, for a
second release of the same window, ``sealed_window_already_released``.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StringConstraints

from . import sealed_window_releases
from .execution_api import Key, result
from .external_agent_api import Actor
from .research_api_errors import CodedErrorRoute, RefusalOut
from .route_access import declare_routes

router = APIRouter(route_class=CodedErrorRoute)


class ReleaseSealedWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiment_id: Annotated[str, StringConstraints(pattern=r"^rexp_[0-9a-f]{32}$")]
    connector_id: Annotated[
        str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$", max_length=128)
    ]
    claim_id: Annotated[str, StringConstraints(pattern=r"^holdout_claim_[0-9a-f]{32}$")]


class SealedWindowReleaseOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    seq: int
    org_id: str
    experiment_id: str
    plan_content_digest: str
    connector_id: str
    window_start: str
    window_end: str
    claim_id: str
    claim_status: str
    statistic_digest: str
    receipt_digest: str
    ledger_entry_hash: str
    released_at: str
    released_by: str
    prev_hash: str
    entry_hash: str


@router.post(
    sealed_window_releases.RELEASE_PATH,
    status_code=201,
    response_model=SealedWindowReleaseOut,
    responses={
        403: {"model": RefusalOut},
        404: {"model": RefusalOut, "description": "No such holdout claim."},
        409: {"model": RefusalOut, "description": "The plan, claim or ledger refuses."},
    },
)
def release_sealed_window(
    body: ReleaseSealedWindow, actor: Actor, key: Key, request: Request
) -> JSONResponse:
    """Release one connector's sealed window, once, by the plan's pre-registered rule."""
    store: Any = request.app.state.research_data
    return result(sealed_window_releases.release(store, actor, key, body.model_dump()))


declare_routes(router, {f"POST {sealed_window_releases.RELEASE_PATH}": "owner"})

"""HTTP routes of the owner's inbox (``owner_inbox``).

Reading, marking and deciding are the owner's; asking the owner is also open to an agent that may
ask questions in the project (the store checks its scope), which may also read its own request and
ask for the fallback that request declared. Deciding runs the record's own owner
command, so a refusal of that command reaches the caller unchanged.
"""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Path, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from . import owner_inbox
from .external_agent_api import Actor, Key
from .models import NonBlank200, StrictRequest
from .owner_inbox import MAX_LISTED, DecideItem, OwnerDecisionRequest, TakeFallback
from .review_jobs import ReviewForbidden, ReviewRefused
from .route_access import declare_routes

router = APIRouter()
ItemId = Annotated[str, Path(min_length=3, max_length=600)]
RequestId = Annotated[str, Path(min_length=1, max_length=128)]
Kind = Literal[
    "campaign_approval",
    "gate_decision",
    "agent_question",
    "decision_request",
    "authority_request",
    "experiment_or_module_change",
    "research_review",
    "trading_data_decision",
    "stuck_campaign",
]
State = Literal["open", "acknowledged", "snoozed"]
Cursor = Annotated[str | None, Query(max_length=2000)]
Limit = Annotated[int, Query(ge=1, le=MAX_LISTED)]

# The inbox's name for each store -> where the app keeps its configured instance.
_STORES = {
    "talk": "agent_talk",
    "campaigns": "campaigns",
    "authority": "agent_authority",
    "interactions": "interactions",
    "experiments": "experiment_definitions",
    "modules": "research_modules",
    "reviews": "review_jobs",
    "data": "research_data",
}


class SnoozeItem(StrictRequest):
    snoozed_until: NonBlank200


def _stores(request: Request) -> dict[str, Any]:
    state = request.app.state
    return {
        name: getattr(state, attribute)
        for name, attribute in _STORES.items()
        if getattr(state, attribute, None) is not None
    }


def _list(request: Request, actor: dict[str, Any], project_id: str | None, **filters: Any):
    listed = owner_inbox.list_inbox(
        request.app.state.store, actor, project_id, stores=_stores(request), **filters
    )
    # A returned dict would go through FastAPI's ``jsonable_encoder``, which costs ten times as
    # much as writing the JSON.
    return JSONResponse(content={**listed, "items": [_encodable(i) for i in listed["items"]]})


def _encodable(item: dict[str, Any]) -> dict[str, Any]:
    """The item as ``jsonable_encoder`` gives it. Most items are plain JSON already, which it
    would not change; it runs on the others, and always on what a plugin returned."""
    if item["kind"] == "trading_data_decision" or not _is_plain(item):
        return jsonable_encoder(item)
    return item


_SCALARS = frozenset({str, int, float, bool, type(None)})


def _is_plain(value: Any) -> bool:
    """Whether ``jsonable_encoder`` would return ``value`` unchanged: only the exact JSON types,
    and at no depth a key that is not a string or that starts with ``_sa``, which it leaves out."""
    waiting = [value]
    while waiting:
        value = waiting.pop()
        kind = type(value)
        if kind in _SCALARS:
            continue
        if kind is dict:
            for key in value:
                if type(key) is not str or key.startswith("_sa"):
                    return False
            waiting.extend(value.values())
        elif kind is list:
            waiting.extend(value)
        else:
            return False
    return True


@router.get("/inbox")
def inbox(
    request: Request,
    actor: Actor,
    kind: Kind | None = None,
    state: State | None = None,
    include_snoozed: bool = False,
    include_acknowledged: bool = True,
    cursor: Cursor = None,
    limit: Limit = 50,
):
    """Everything that waits for the calling owner, in every project they can reach."""
    return _list(
        request,
        actor,
        None,
        kind=kind,
        state=state,
        include_snoozed=include_snoozed,
        include_acknowledged=include_acknowledged,
        cursor=cursor,
        limit=limit,
    )


@router.get("/projects/{project_id}/inbox")
def project_inbox(
    project_id: str,
    request: Request,
    actor: Actor,
    kind: Kind | None = None,
    state: State | None = None,
    include_snoozed: bool = False,
    include_acknowledged: bool = True,
    cursor: Cursor = None,
    limit: Limit = 50,
):
    """The same list for one project. Instance-wide items appear only in ``GET /inbox``."""
    return _list(
        request,
        actor,
        project_id,
        kind=kind,
        state=state,
        include_snoozed=include_snoozed,
        include_acknowledged=include_acknowledged,
        cursor=cursor,
        limit=limit,
    )


@router.post("/inbox/{item_id}/acknowledge")
def acknowledge(item_id: ItemId, request: Request, actor: Actor):
    return owner_inbox.acknowledge_item(
        request.app.state.store, actor, item_id, stores=_stores(request)
    )


@router.post("/inbox/{item_id}/snooze")
def snooze(item_id: ItemId, body: SnoozeItem, request: Request, actor: Actor):
    return owner_inbox.snooze_item(
        request.app.state.store, actor, item_id, body.snoozed_until, stores=_stores(request)
    )


@router.post("/inbox/{item_id}/decide")
def decide(item_id: ItemId, body: DecideItem, request: Request, actor: Actor, key: Key):
    """Decide the item as it was read (``subject_digest``, ``expected_revision``); 409 with
    ``item_changed``, ``item_already_settled`` or ``action_not_allowed`` when it cannot be."""
    try:
        status, response = owner_inbox.decide_item(
            request.app.state.store, actor, item_id, body, key, stores=_stores(request)
        )
    except (ReviewForbidden, ReviewRefused) as refusal:
        # The same bodies as the review-job routes.
        forbidden = isinstance(refusal, ReviewForbidden)
        return JSONResponse(
            status_code=403 if forbidden else refusal.status,
            content={
                "detail": str(refusal) if forbidden else refusal.reason,
                "reason": refusal.reason,
            },
        )
    return JSONResponse(status_code=status, content=response)


@router.post("/projects/{project_id}/owner-decision-requests")
def request_owner_decision(
    project_id: str, body: OwnerDecisionRequest, request: Request, actor: Actor, key: Key
):
    status, response = owner_inbox.create_owner_decision_request(
        request.app.state.store, actor, project_id, body, key, stores=_stores(request)
    )
    return JSONResponse(status_code=status, content=response)


@router.get("/projects/{project_id}/owner-decision-requests/{request_id}")
def owner_decision_request(project_id: str, request_id: RequestId, request: Request, actor: Actor):
    """Where the caller's own request stands. A person may read any but one about an MCP call that
    is not theirs to approve."""
    return owner_inbox.read_owner_decision_request(
        request.app.state.store, actor, project_id, request_id, stores=_stores(request)
    )


@router.post("/projects/{project_id}/owner-decision-requests/{request_id}/fallback")
def owner_decision_fallback(
    project_id: str,
    request_id: RequestId,
    body: TakeFallback,
    request: Request,
    actor: Actor,
    key: Key,
):
    """Go on without an answer after the deadline: only with a fallback from the server's list."""
    status, response = owner_inbox.take_decision_fallback(
        request.app.state.store,
        actor,
        project_id,
        request_id,
        body,
        key,
        stores=_stores(request),
    )
    return JSONResponse(status_code=status, content=response)


declare_routes(
    router,
    {
        "GET /inbox": "owner",
        "GET /projects/{project_id}/inbox": "owner",
        "POST /inbox/{item_id}/acknowledge": "owner",
        "POST /inbox/{item_id}/snooze": "owner",
        "POST /inbox/{item_id}/decide": "owner",
        "POST /projects/{project_id}/owner-decision-requests": "propose",
        "GET /projects/{project_id}/owner-decision-requests/{request_id}": "read",
        "POST /projects/{project_id}/owner-decision-requests/{request_id}/fallback": "propose",
    },
)

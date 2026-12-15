"""Human routes of the Salad settlement true-up (refused while the settlement policy is off)."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from .api import idempotency_key, principal
from .salad_trueup import (
    ENABLEMENT_PATH,
    LATCH_ACK_PATH,
    STATUS_PATH,
    TRUEUPS_PATH,
    AcknowledgeLatch,
    EnableRelease,
    RecordTrueupPeriod,
    SaladTrueupStore,
)
from .store import canonical_digest

router = APIRouter()
Actor = Annotated[dict[str, Any], Depends(principal)]
Key = Annotated[str, Depends(idempotency_key)]


def trueup(request: Request) -> SaladTrueupStore:
    return request.app.state.salad_trueup


Trueup = Annotated[SaladTrueupStore, Depends(trueup)]


@router.post(TRUEUPS_PATH)
def record_trueup_period(
    body: RecordTrueupPeriod, actor: Actor, key: Key, store: Trueup
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    status, content = store.record_period(actor, key, canonical_digest(payload), payload)
    return JSONResponse(status_code=status, content=content)


@router.post(ENABLEMENT_PATH)
def enable_trueup_release(
    body: EnableRelease, actor: Actor, key: Key, store: Trueup
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    status, content = store.enable_release(actor, key, canonical_digest(payload), payload)
    return JSONResponse(status_code=status, content=content)


@router.post(LATCH_ACK_PATH)
def acknowledge_trueup_latch(
    body: AcknowledgeLatch, actor: Actor, key: Key, store: Trueup
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    status, content = store.acknowledge_latch(actor, key, canonical_digest(payload), payload)
    return JSONResponse(status_code=status, content=content)


@router.get(STATUS_PATH)
def trueup_status(actor: Actor, store: Trueup) -> dict[str, Any]:
    return store.status(actor)

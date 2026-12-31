"""Fidelity-cascade routes: validate and admit a cascade, sample, promote and verify.

The order is fixed. ``POST .../fidelity-cascades`` stores the cascade and the commitments to
server-drawn nonces before the campaign's stages run. ``.../recomputation-sample`` fixes the one
submission of a rule and answers which candidates a separate attempt must evaluate again.
``.../promotions`` compares that recomputation and records the promotion. ``.../promotions/verify``
checks a record against what was stored.

``.../validate`` works before the campaign exists and returns the first sent set, which the campaign
then pins as an input. A later level runs in a campaign submitted after the promotion into it.

No request model has a field for a nonce, a commitment, a rule or a limit after admission, and
unknown fields are refused. The state and every check are in ``fidelity_cascade_commands``.

A refused command answers 409 with ``detail``, a stable ``code`` and the candidates concerned. The
two read-only checks answer 200 with ``valid`` or ``verified`` false and every refusal found.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .api import idempotency_key
from .candidate_sets import CandidateSet
from .external_agent_api import Actor
from .fidelity_cascade import CascadeSpec, PromotionRecord
from .fidelity_cascade_commands import CascadeRefused, FidelityCascadeStore
from .models import NonBlank200, Sha256Digest
from .research_api_errors import CodedErrorRoute
from .route_access import declare_routes

MAX_CANDIDATES = 20_000

router = APIRouter(route_class=CodedErrorRoute)
Key = Annotated[str, Depends(idempotency_key)]


def cascade_store(request: Request) -> FidelityCascadeStore:
    return FidelityCascadeStore(request.app.state.store.database_path.parent)


Cascades = Annotated[FidelityCascadeStore, Depends(cascade_store)]
ProposedIds = Annotated[list[NonBlank200], Field(max_length=MAX_CANDIDATES)] | None


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CascadeCandidate(_Body):
    """What a candidate is. Outcomes and estimates come only from stages."""

    candidate_id: NonBlank200
    content_digest: Sha256Digest
    group_keys: dict[str, str] = Field(default_factory=dict)
    parent_id: str | None = None


class AdmitCascade(_Body):
    campaign_id: NonBlank200
    cascade: CascadeSpec
    candidates: Annotated[list[CascadeCandidate], Field(min_length=1, max_length=MAX_CANDIDATES)]


class ValidateCascade(AdmitCascade):
    """Without a campaign, the answer gives the first sent set to pin in the one to submit."""

    campaign_id: NonBlank200 | None = None


class _Sets(_Body):
    server_sent_set: CandidateSet
    input_set: CandidateSet
    external_proposed_ids: ProposedIds = None


class RequestSample(_Sets):
    to_level: NonBlank200
    promoting_attempt_id: NonBlank200


class PromoteCandidates(_Sets):
    to_level: NonBlank200
    recomputed_set: CandidateSet | None = None
    recomputation_attempt_id: NonBlank200 | None = None


class ReplayEvidence(_Sets):
    recomputed_set: CandidateSet | None = None


class VerifyPromotion(_Body):
    record: PromotionRecord
    replay: ReplayEvidence | None = None


def _refused(error: CascadeRefused) -> JSONResponse:
    return JSONResponse(status_code=409, content=error.body())


_BASE = "/projects/{project_id}/fidelity-cascades"


@router.post(_BASE + "/validate")
def validate_cascade(
    project_id: str, body: ValidateCascade, actor: Actor, store: Cascades
) -> dict[str, Any]:
    """Dry run of admission that also returns the first sent set; stores and commits to nothing."""
    return store.validate(actor, project_id, body.model_dump(mode="json"))


@router.post(_BASE, status_code=201)
def admit_cascade(
    project_id: str, body: AdmitCascade, actor: Actor, key: Key, store: Cascades
) -> JSONResponse:
    """Store a cascade and its nonce commitments. It approves and starts nothing."""
    try:
        status, content = store.admit(actor, project_id, key, body.model_dump(mode="json"))
    except CascadeRefused as error:
        return _refused(error)
    return JSONResponse(status_code=status, content=content)


@router.get(_BASE + "/{admission_id}")
def get_cascade(
    project_id: str, admission_id: str, actor: Actor, store: Cascades
) -> dict[str, Any]:
    """The admitted cascade and the state of each rule. A nonce appears only in a record."""
    return store.status(actor, project_id, admission_id)


@router.post(_BASE + "/{admission_id}/recomputation-sample")
def request_recomputation_sample(
    project_id: str,
    admission_id: str,
    body: RequestSample,
    actor: Actor,
    key: Key,
    store: Cascades,
) -> JSONResponse:
    """Fix the rule's one submission and draw the candidates to evaluate again."""
    try:
        return JSONResponse(store.submit(actor, project_id, admission_id, key, body))
    except CascadeRefused as error:
        return _refused(error)


@router.post(_BASE + "/{admission_id}/promotions", status_code=201)
def promote_candidates(
    project_id: str,
    admission_id: str,
    body: PromoteCandidates,
    actor: Actor,
    key: Key,
    store: Cascades,
) -> JSONResponse:
    """Compare the recomputation and record the promotion, or record the dispute."""
    try:
        status, content = store.promote(actor, project_id, admission_id, key, body)
    except CascadeRefused as error:
        return _refused(error)
    return JSONResponse(status_code=status, content=content)


@router.post(_BASE + "/{admission_id}/promotions/verify")
def verify_promotion(
    project_id: str, admission_id: str, body: VerifyPromotion, actor: Actor, store: Cascades
) -> dict[str, Any]:
    """Check a record against the stored commitment and digest; ``replay`` repeats it."""
    return store.verify(actor, project_id, admission_id, body)


declare_routes(
    router,
    {
        "POST /projects/{project_id}/fidelity-cascades/validate": "read",
        "POST /projects/{project_id}/fidelity-cascades": "propose",
        "GET /projects/{project_id}/fidelity-cascades/{admission_id}": "read",
        "POST /projects/{project_id}/fidelity-cascades/{admission_id}/recomputation-sample": (
            "propose"
        ),
        "POST /projects/{project_id}/fidelity-cascades/{admission_id}/promotions": "propose",
        "POST /projects/{project_id}/fidelity-cascades/{admission_id}/promotions/verify": "read",
    },
)

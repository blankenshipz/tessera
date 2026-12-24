"""REST surface: two GET handlers, and an optional FastAPI router over them.

The handlers need no web framework. Core does not mount the router; a host application includes
it and supplies the evidence source, which is also where it authenticates the caller.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

from ._errors import ViewRefused
from .gate import MODULE_DISABLED, Gate, require_enabled
from .source import EvidenceSource, comparison_from, rollout_from

PREFIX = "/worldsim/views"
_STATUS = {MODULE_DISABLED: 409, "evidence_not_found": 404}


class RestResponse(NamedTuple):
    status: int
    body: dict[str, Any]


def _answer(build: Callable[[], dict[str, Any]], gate: Gate | None) -> RestResponse:
    try:
        require_enabled(gate)
        return RestResponse(200, build())
    except ViewRefused as refused:
        return RestResponse(_STATUS.get(refused.code, 422), refused.payload())


def get_comparison(
    source: EvidenceSource, report_digests: Sequence[str], *, gate: Gate | None = None
) -> RestResponse:
    """``GET /worldsim/views/comparison?report=DIGEST&report=DIGEST``"""
    return _answer(lambda: comparison_from(source, report_digests), gate)


def get_rollout(
    source: EvidenceSource, rollout_id: str, *, gate: Gate | None = None
) -> RestResponse:
    """``GET /worldsim/views/rollouts/{rollout_id}``"""
    return _answer(lambda: rollout_from(source, rollout_id), gate)


def build_fastapi_router(get_source: Callable[..., EvidenceSource], *, gate: Gate | None = None):
    """An ``APIRouter`` with GET routes only. Needs FastAPI.

    ``get_source`` is a FastAPI dependency, resolved per request: authenticate the caller there
    and return a source limited to what that caller may read. The router adds no authentication.
    FastAPI resolves it before the gate runs, so it must not load evidence: that belongs in the
    source's own methods, which are called only when the module is enabled.

    Routes run in worker threads. Use ``registry_gate`` (the default) inside the control service
    and ``state_dir_gate`` in any other process; a ``connection_gate`` is bound to the thread of
    its connection.
    """
    from fastapi import APIRouter, Depends, Query
    from fastapi.responses import JSONResponse

    refusals = {
        404: {"description": "The evidence was not found (`evidence_not_found`)."},
        409: {"description": f"The module is not enabled (`{MODULE_DISABLED}`)."},
        422: {"description": "The evidence or the request cannot be shown."},
    }
    router = APIRouter(prefix=PREFIX, tags=["worldsim"], responses=refusals)

    allowed_source = Depends(get_source)
    # ``report`` has a default so that a disabled module is reported before a missing parameter.
    digests = Query(default=[])

    @router.get("/comparison")
    def comparison(report: list[str] = digests, source: Any = allowed_source):
        answer = get_comparison(source, report, gate=gate)
        return JSONResponse(answer.body, answer.status)

    @router.get("/rollouts/{rollout_id}")
    def rollout(rollout_id: str, source: Any = allowed_source):
        answer = get_rollout(source, rollout_id, gate=gate)
        return JSONResponse(answer.body, answer.status)

    return router

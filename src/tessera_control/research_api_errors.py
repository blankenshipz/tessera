"""Machine-readable refusals for the research routers (agent-loop tool boundary).

The app-wide handler answers a ``StoreError`` with ``{"detail": ...}`` only, except that
route-access and registry refusals (ADR 0201) and the documented holdout / plan-seal
admission refusals (docs/trading-module-v1.md) add ``code``; a refusal's stable code is a
prefix of ``detail`` or an attribute of the exception. Research routers use
:class:`CodedErrorRoute`, which answers the same status with the same ``detail`` plus a
``code`` field, so a tool-calling agent can branch on the refusal without parsing prose:

* the exception's ``code`` attribute when it has one (``ModulePinRefused``,
  ``ExperimentBindingRefused``, ``RequiredCheckRefused``, ``AttemptLedgerRefused`` ...);
* else the ``snake_case:`` prefix of ``detail`` (the documented 409 codes);
* else a generic code for the status (``not_found``, ``forbidden``, ``conflict``,
  ``invalid``, ``invalid_request``);
* an HTTP exception raised by a dependency keeps its status, ``detail`` and headers and gains
  the generic code: an authentication failure keeps ``Unauthorized`` and its headers and adds
  ``unauthorized``. One with a status outside that list, or a non-string ``detail``, is left
  to the app's handler unchanged.

Statuses are unchanged (404, 409, 403, 401, 400; 422 for validation). Validation errors keep the
app's opaque ``"Invalid request."`` detail. OpenAPI documents 400, 401, 403, 404 and 422 as
``RefusalOut`` unless the route declares its own entry; a 409 is documented only by the routes
that can answer one, with their codes.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.exceptions import HTTPException

from .store import Conflict, Forbidden, NotFound, StoreError

_PREFIX = re.compile(r"^([a-z][a-z0-9_]{2,63}):\s")


class RefusalOut(BaseModel):
    """Every non-2xx body from a research route: prose plus a stable machine code."""

    detail: str
    code: str


def refusal_status(error: StoreError) -> int:
    if isinstance(error, NotFound):
        return 404
    if isinstance(error, Conflict):
        return 409
    if isinstance(error, Forbidden):
        return 403
    return 400


_GENERIC = {404: "not_found", 409: "conflict", 403: "forbidden", 400: "invalid"}
_HTTP_CODES = {401: "unauthorized", **_GENERIC}
_DEFAULT_RESPONSES = {
    400: "Refused as invalid (`invalid`), for example a mutation without `Idempotency-Key`.",
    401: "No valid bearer credential (`unauthorized`).",
    403: "The credential may not use this route or record (`forbidden`, or a route-access code).",
    404: "The record was not found in the caller's project (`not_found`).",
}


def refusal_code(error: Exception, status: int) -> str:
    code = getattr(error, "code", None)
    if isinstance(code, str) and code:
        return code
    match = _PREFIX.match(str(error))
    if match is not None:
        return match.group(1)
    return _GENERIC.get(status, "invalid")


class CodedErrorRoute(APIRoute):
    """An ``APIRoute`` whose refusals (store, HTTP, validation) carry ``code``."""

    def __init__(self, path: str, endpoint: Callable[..., Any], **kwargs: Any) -> None:
        responses = dict(kwargs.get("responses") or {})
        responses.setdefault(
            422, {"model": RefusalOut, "description": "Invalid request (`invalid_request`)."}
        )
        for status, text in _DEFAULT_RESPONSES.items():
            responses.setdefault(status, {"model": RefusalOut, "description": text})
        kwargs["responses"] = responses
        super().__init__(path, endpoint, **kwargs)

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def coded(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                return JSONResponse(
                    status_code=422,
                    content={"detail": "Invalid request.", "code": "invalid_request"},
                )
            except HTTPException as error:
                code = _HTTP_CODES.get(error.status_code)
                if code is None or not isinstance(error.detail, str):
                    raise
                return JSONResponse(
                    status_code=error.status_code,
                    content={"detail": error.detail, "code": code},
                    headers=error.headers,
                )
            except StoreError as error:
                status = refusal_status(error)
                return JSONResponse(
                    status_code=status,
                    content={"detail": str(error), "code": refusal_code(error, status)},
                )

        return coded

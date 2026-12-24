"""Refuse a JSON body holding text that is not Unicode, before any route can store it."""

from __future__ import annotations

import json
import re
from email.message import Message as Header
from typing import Any

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

INVALID_REQUEST = {"detail": "Invalid request.", "code": "invalid_request"}

_SURROGATE = re.compile("[\ud800-\udfff]")
# The only ways a surrogate can enter decoded JSON: an escape, its raw three-byte form, or a
# UTF-16/32 body (which always holds NUL bytes). Any other body needs no second parse.
_POSSIBLE = re.compile(rb"\\u[dD][89a-fA-F]|\xed[\xa0-\xbf]|\x00")


class RefuseSurrogateTextMiddleware:
    """Answer 422 when a JSON string or object key holds a lone UTF-16 surrogate.

    Python's parser accepts one and SQLite stores its escaped form, but no reply containing it
    can be encoded, so the record would be written and then be unreadable. Everything else,
    including a body that is not valid JSON, reaches the app as it was received. Responses are
    not touched.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _is_json(Headers(scope=scope).get("content-type")):
            await self.app(scope, receive, send)
            return
        messages: list[Message] = []
        while True:
            message = await receive()
            messages.append(message)
            # A disconnect is replayed too: the app decides what an incomplete body means.
            if message["type"] != "http.request" or not message.get("more_body", False):
                break
        if messages[-1]["type"] == "http.request" and _has_surrogate(
            b"".join(message.get("body", b"") for message in messages)
        ):
            await JSONResponse(INVALID_REQUEST, status_code=422)(scope, receive, send)
            return
        replay = iter(messages)

        async def replayed_receive() -> Message:
            for message in replay:
                return message
            return await receive()

        await self.app(scope, replayed_receive, send)


def _is_json(content_type: str | None) -> bool:
    # The same reading of the header as FastAPI's, so both agree on what is parsed as JSON.
    if not content_type:
        return False
    header = Header()
    header["content-type"] = content_type
    subtype = header.get_content_subtype()
    return header.get_content_maintype() == "application" and (
        subtype == "json" or subtype.endswith("+json")
    )


def _has_surrogate(body: bytes) -> bool:
    if _POSSIBLE.search(body) is None:
        return False
    try:
        pending: list[Any] = [json.loads(body)]
    except (ValueError, RecursionError):
        return False  # not readable as JSON: the app refuses it as before
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if _SURROGATE.search(item):
                return True
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False

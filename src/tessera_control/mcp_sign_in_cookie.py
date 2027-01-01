"""The cookie that ties an MCP sign-in to the browser that started it.

It holds a random nonce. The control plane keeps only a digest of the sign-in's ``state`` and the
nonce together, so a ``state`` that reaches another browser is worth nothing there. The cookie is
named after the ``state``, so two sign-ins of one browser do not replace each other.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterable, Mapping

from starlette.responses import Response

CALLBACK_PATH = "/mcp-oauth/callback"
LIFETIME_SECONDS = 600  # as long as the sign-in itself
_PREFIX = "tessera_mcp_sign_in_"
_NONCE = re.compile(r"[A-Za-z0-9_-]{43}")
_SET_COOKIE = re.compile(rf"({_PREFIX}[0-9a-f]{{16}})=({_NONCE.pattern})(?:;.*)?")


def new_nonce() -> str:
    return secrets.token_urlsafe(32)


def cookie_name(state: str) -> str:
    digest = hashlib.sha256(state.encode("utf-8", "surrogatepass")).hexdigest()
    return f"{_PREFIX}{digest[:16]}"


def nonce_of(cookies: Mapping[str, str], state: str) -> str | None:
    """The nonce a browser returned for this sign-in, or ``None``."""
    nonce = cookies.get(cookie_name(state), "")
    return nonce if _NONCE.fullmatch(nonce) else None


def relayed(set_cookie_headers: Iterable[str]) -> tuple[str, str] | None:
    """The name and value of the sign-in cookie among an upstream's ``Set-Cookie`` headers."""
    for header in set_cookie_headers:
        found = _SET_COOKIE.fullmatch(header)
        if found:
            return found[1], found[2]
    return None


def set_sign_in_cookie(response: Response, cookie: tuple[str, str], *, secure: bool) -> None:
    """``Lax``, not ``Strict``: the provider's redirect to the callback is cross-site."""
    name, value = cookie
    response.set_cookie(
        name, value, max_age=LIFETIME_SECONDS, path=CALLBACK_PATH, secure=secure,
        httponly=True, samesite="lax",
    )  # fmt: skip

"""Allowlisted forwarder from the web interface to one fixed control plane.

Only routes listed in ``web/proxy-allowlist.json`` are reachable. Request headers are rebuilt
from scratch, so nothing the browser sends can choose the upstream, its credential or its host.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

import httpx
from starlette.requests import ClientDisconnect, Request

MAX_RAW_PATH_BYTES = 2048
MAX_REQUEST_BYTES = 128 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
ARTIFACT_CONTENT_PATH = "/artifact-manifests/{id}/artifacts/{id}/content"
OWNER_AUTOMATION_LABEL = "desktop-owner"
UPSTREAM_TIMEOUT_SECONDS = 15.0
UPSTREAM_DEADLINE_SECONDS = 60.0
REQUEST_BODY_TIMEOUT_SECONDS = 30.0

_METHODS = frozenset({"GET", "POST", "PUT"})
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
_TEMPLATE = re.compile(r"(?:/(?:[a-z][a-z-]*|\{[a-z_]+\}))+")
_FORBIDDEN_PATH = re.compile(r"\.\.|//|\\|%2f|%5c|%2e|%[01][0-9a-f]|%7f|[\x00-\x20\x7f-\xff]", re.I)
_QUERY_VALUE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
# Keys whose control-plane format _QUERY_VALUE cannot express; the exact format replaces it.
_QUERY_VALUES = {
    "policy_ref": re.compile(r"[a-z][a-z0-9_-]{0,63}@[a-f0-9]{64}"),
    "cursor": re.compile(r"[A-Za-z0-9_-]{1,1996}={0,2}"),
}
_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ARTIFACT_DIGEST = re.compile(r"[a-f0-9]{64}")


class ProxyRefusal(Exception):
    """A request the proxy will not forward, or an upstream answer it will not relay."""

    def __init__(self, status: int, detail: str, headers: Mapping[str, str] | None = None):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.headers = dict(headers or {})


@dataclass(frozen=True)
class Route:
    method: str
    template: str
    query: frozenset[str]
    pattern: re.Pattern[str]


@dataclass(frozen=True)
class ProxyReply:
    status: int
    body: bytes
    headers: dict[str, str]


def checked_path(raw: bytes) -> str:
    """Decode a raw request path, refusing anything another parser could read differently."""
    if len(raw) > MAX_RAW_PATH_BYTES:
        raise ProxyRefusal(400, "Request path is too long.")
    path = raw.decode("latin-1")
    if (
        not path.startswith("/")
        or _FORBIDDEN_PATH.search(path)
        or "." in path.split("/")
        or "?" in path
        or "#" in path
    ):
        raise ProxyRefusal(400, "Request path is not accepted.")
    return path


class Allowlist:
    """The closed set of control-plane routes the browser may reach."""

    def __init__(self, document: object):
        if not isinstance(document, dict) or set(document) != {"version", "parameters", "routes"}:
            raise ValueError("proxy allowlist must contain version, parameters and routes")
        if document["version"] != 1:
            raise ValueError("unsupported proxy allowlist version")
        parameters = document["parameters"]
        rows = document["routes"]
        if not isinstance(parameters, dict) or not isinstance(rows, list) or not rows:
            raise ValueError("proxy allowlist is malformed")
        self.routes = tuple(self._route(row, parameters) for row in rows)
        if len({(route.method, route.template) for route in self.routes}) != len(self.routes):
            raise ValueError("proxy allowlist repeats a route")

    @classmethod
    def load(cls, path: Path) -> Allowlist:
        return cls(json.loads(path.read_text(encoding="utf-8")))

    @staticmethod
    def _route(row: object, parameters: dict[str, str]) -> Route:
        if not isinstance(row, dict) or set(row) != {"method", "path", "query"}:
            raise ValueError("proxy allowlist entry must contain method, path and query")
        method, template, query = row["method"], row["path"], row["query"]
        if method not in _METHODS or not _TEMPLATE.fullmatch(template):
            raise ValueError(f"proxy allowlist entry is invalid: {method} {template}")
        parts = []
        for segment in template.split("/")[1:]:
            name = _PLACEHOLDER.fullmatch(segment)
            parts.append(f"(?:{parameters[name[1]]})" if name else re.escape(segment))
        return Route(method, template, frozenset(query), re.compile("/" + "/".join(parts)))

    def match(self, method: str, path: str) -> Route:
        """Return the route for an already checked path, or refuse it."""
        found = [route for route in self.routes if route.pattern.fullmatch(path)]
        if not found:
            raise ProxyRefusal(404, "This route is not available through the web interface.")
        for route in found:
            if route.method == method:
                return route
        allowed = ", ".join(sorted({route.method for route in found}))
        raise ProxyRefusal(405, "Method not allowed.", {"Allow": allowed})


def filtered_query(route: Route, raw: bytes) -> str:
    """Re-encode the query, refusing keys the route does not list and repeated keys."""
    if not raw:
        return ""
    refusal = ProxyRefusal(400, "Request query is not accepted.")
    if len(raw) > MAX_RAW_PATH_BYTES:
        raise refusal
    try:
        pairs = parse_qsl(
            raw.decode("ascii"),
            keep_blank_values=True,
            strict_parsing=True,
            errors="strict",
            max_num_fields=8,
        )
    except ValueError:
        raise refusal from None
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys) or not set(keys) <= route.query:
        raise refusal
    if any(not _QUERY_VALUES.get(key, _QUERY_VALUE).fullmatch(value) for key, value in pairs):
        raise refusal
    return urlencode(pairs)


async def read_json_body(request: Request, limit: int) -> bytes:
    """Read a bounded ``application/json`` body."""
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type != "application/json":
        raise ProxyRefusal(415, "Request body must be application/json.")
    too_large = ProxyRefusal(413, "Request body exceeds the byte limit.")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared[:20]) > limit:
        raise too_large
    body = bytearray()
    try:
        async with asyncio.timeout(REQUEST_BODY_TIMEOUT_SECONDS):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise too_large
                body.extend(chunk)
    except TimeoutError:
        raise ProxyRefusal(408, "Request body deadline exceeded.") from None
    except ClientDisconnect:
        raise ProxyRefusal(400, "Request body was not received.") from None
    return bytes(body)


class ControlProxy:
    """Forwards allowlisted requests to the upstream fixed at startup."""

    def __init__(
        self,
        upstream: str,
        allowlist: Allowlist,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.upstream = upstream
        self.allowlist = allowlist
        # One client serves every session, so it must never keep an upstream cookie.
        no_cookies = CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))
        self._client = httpx.AsyncClient(
            transport=transport,
            cookies=no_cookies,
            follow_redirects=False,
            trust_env=False,
            timeout=UPSTREAM_TIMEOUT_SECONDS,
            headers={"User-Agent": "tessera-web", "Accept-Encoding": "identity"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _send(
        self, method: str, target: str, headers: dict[str, str], body: bytes | None, limit: int
    ) -> tuple[int, httpx.Headers, bytes]:
        """One upstream exchange. Failures carry no upstream detail."""
        unavailable = ProxyRefusal(502, "Control plane is unavailable.")
        content = bytearray()
        try:
            async with asyncio.timeout(UPSTREAM_DEADLINE_SECONDS):
                async with self._client.stream(
                    method, self.upstream + target, headers=headers, content=body
                ) as response:
                    if 300 <= response.status_code < 400:
                        raise unavailable
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > limit:
                            raise ProxyRefusal(502, "Control response is too large.")
                        content.extend(chunk)
                    return response.status_code, response.headers, bytes(content)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError):
            raise unavailable from None

    async def accepts(self, token: str) -> bool:
        """Whether the control plane authenticates this token (``GET /me``)."""
        status, _, body = await self._send(
            "GET", "/me", {"Authorization": f"Bearer {token}"}, None, MAX_RESPONSE_BYTES
        )
        if status in (401, 403):
            return False
        if status == 400:
            # What the control plane answers when its trusted hosts omit the --upstream host.
            raise ProxyRefusal(
                502,
                "The control plane refused this web server's address. "
                "Its --trusted-host list must include the --upstream host.",
            )
        if status != 200:
            raise ProxyRefusal(502, "Control plane is unavailable.")
        try:
            identity = json.loads(body)
        except ValueError:
            return False
        return isinstance(identity, dict) and all(
            isinstance(identity.get(key), str) and identity[key]
            for key in ("principal_id", "org_id")
        )

    async def forward(self, request: Request, raw_path: bytes, token: str) -> ProxyReply:
        """Forward one authenticated browser request, already checked for CSRF."""
        path = checked_path(raw_path)
        route = self.allowlist.match(request.method, path)
        query = filtered_query(route, request.scope.get("query_string", b""))
        headers = {"Authorization": f"Bearer {token}"}
        body = None
        if route.method != "GET":
            key = request.headers.get("idempotency-key", "")
            if not _IDEMPOTENCY_KEY.fullmatch(key):
                raise ProxyRefusal(400, "A valid Idempotency-Key is required.")
            headers |= {"Content-Type": "application/json", "Idempotency-Key": key}
            if request.headers.get("x-tessera-automation") == OWNER_AUTOMATION_LABEL:
                headers["X-Tessera-Automation"] = OWNER_AUTOMATION_LABEL
            body = await read_json_body(request, MAX_REQUEST_BYTES)
        artifact = route.template == ARTIFACT_CONTENT_PATH
        status, upstream, content = await self._send(
            route.method,
            f"{path}?{query}" if query else path,
            headers,
            body,
            MAX_ARTIFACT_BYTES if artifact else MAX_RESPONSE_BYTES,
        )
        # Never relay a type the browser could render; JSON and opaque bytes are enough.
        media_type = upstream.get("content-type", "").split(";")[0].strip().lower()
        relayed = {
            "Content-Type": "application/json"
            if media_type == "application/json"
            else "application/octet-stream"
        }
        digest = upstream.get("x-tessera-artifact-sha256", "")
        if artifact and _ARTIFACT_DIGEST.fullmatch(digest):
            relayed["X-Tessera-Artifact-Sha256"] = digest
        return ProxyReply(status, content, relayed)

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

from .mcp_sign_in_cookie import relayed as sign_in_cookie

MAX_RAW_PATH_BYTES = 2048
MAX_REQUEST_BYTES = 128 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
SIGN_IN_START_PATH = "/mcp-connectors/{id}/oauth/start"
ARTIFACT_CONTENT_PATH = "/artifact-manifests/{id}/artifacts/{id}/content"
OWNER_AUTOMATION_LABEL = "desktop-owner"
UPSTREAM_TIMEOUT_SECONDS = 15.0
UPSTREAM_DEADLINE_SECONDS = 60.0
REQUEST_BODY_TIMEOUT_SECONDS = 30.0

_METHODS = frozenset({"GET", "POST", "PUT", "DELETE"})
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

# Lists whose records hold private text or files. The page shows only counts and times of them, so
# only these fields are relayed; desktop/connection.mjs picks the same ones.
MEMORY_RECORDS_PATH = "/projects/{id}/memory-records"
AGENT_CONTEXTS_PATH = "/projects/{id}/agent-contexts"
_MEMORY_RECORD_FIELDS = ("project_id", "updated_at")
_MEMORY_LIST_FIELDS = ("total", "limit", "offset", "quota_warning")
_QUOTA_FIELDS = ("active_records", "max_records")
# The kinds the page names. It counts any other kind from the total of active records.
_MEMORY_KINDS = (
    "working",
    "run_summary",
    "handoff",
    "fact",
    "lesson",
    "anti_pattern",
    "preference",
    "hypothesis",
    "decision",
)
_CONTEXT_FIELDS = ("project_id", "created_at", "classification")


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
    sign_in_cookie: tuple[str, str] | None = None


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


def _picked(record: object, fields: tuple[str, ...]) -> dict[str, object] | None:
    if not isinstance(record, dict):
        return None
    return {name: record[name] for name in fields if name in record}


def _counts(record: object, fields: tuple[str, ...]) -> dict[str, object]:
    """The named fields that hold a count. Any other value is left out, as if it was not sent."""
    found = _picked(record, fields) or {}
    return {name: value for name, value in found.items() if type(value) is int and value >= 0}


def _quota_facts(quota: dict[str, object]) -> dict[str, object]:
    """The record counts and the record limit, without sizes, utilization or limits by kind."""
    facts = _counts(quota, _QUOTA_FIELDS)
    kinds = quota.get("by_kind")
    if isinstance(kinds, dict):
        facts["by_kind"] = {
            kind: count
            for kind in _MEMORY_KINDS
            if (count := _counts(kinds.get(kind), ("active_records",)))
        }
    return facts


def _memory_facts(reply: dict[str, object]) -> dict[str, object]:
    facts = _picked(reply, _MEMORY_LIST_FIELDS) or {}
    quota = reply.get("quota")
    if isinstance(quota, dict):
        facts["quota"] = _quota_facts(quota)
    records = reply.get("records")
    if isinstance(records, list):
        facts["records"] = [_picked(record, _MEMORY_RECORD_FIELDS) for record in records]
    return facts


def _context_facts(reply: dict[str, object]) -> dict[str, object]:
    contexts = reply.get("contexts")
    if not isinstance(contexts, list):
        return {}
    relayed: dict[str, object] = {
        "contexts": [
            {**facts, "artifact": "artifact_id" in record}
            if (facts := _picked(record, _CONTEXT_FIELDS)) is not None
            else None
            for record in contexts
        ]
    }
    # Null is the end of the list. Without the field, as from an older control plane, or with an
    # unusable value, the page must not learn that the list ended.
    following = reply.get("next_offset", False)
    if following is None or (type(following) is int and following > 0):
        relayed["next_offset"] = following
    return relayed


_FACTS = {MEMORY_RECORDS_PATH: _memory_facts, AGENT_CONTEXTS_PATH: _context_facts}


def relayed_facts(template: str, content: bytes) -> bytes:
    """The reply of a private list without its text, files and identifiers. One that cannot be
    read becomes an empty object, which the page reports as an unusable answer."""
    try:
        reply = json.loads(content)
    except (ValueError, RecursionError):
        reply = None
    facts = _FACTS[template](reply) if isinstance(reply, dict) else {}
    return json.dumps(facts, separators=(",", ":")).encode()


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
        private = route.method == "GET" and route.template in _FACTS
        status, upstream, content = await self._send(
            route.method,
            f"{path}?{query}" if query else path,
            headers,
            body,
            MAX_ARTIFACT_BYTES if artifact else MAX_RESPONSE_BYTES,
        )
        if private:
            if status == 200:
                content = relayed_facts(route.template, content)
            else:
                content = b'{"detail":"The control plane refused the request."}'
            return ProxyReply(status, content, {"Content-Type": "application/json"})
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
        # The one cookie that is relayed: the callback of a sign-in needs it back on this origin.
        starts = route.method == "POST" and route.template == SIGN_IN_START_PATH
        cookie = sign_in_cookie(upstream.get_list("set-cookie")) if starts else None
        return ProxyReply(status, content, relayed, cookie)

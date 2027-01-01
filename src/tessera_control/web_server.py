"""Remote, mobile-friendly web interface: ``python -m tessera_control.web_server``.

Serves the unmodified desktop renderer with a small ``web/`` overlay, signs browsers in with a
control-plane credential, and proxies an allowlisted set of routes. It holds no database and
grants no authority: every decision stays with the control plane behind it.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import re
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, parse_qs, parse_qsl, urlencode, urlsplit

import httpx
from fastapi import FastAPI
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .mcp_sign_in_cookie import CALLBACK_PATH as OAUTH_CALLBACK_PATH
from .mcp_sign_in_cookie import cookie_name as sign_in_cookie_name
from .mcp_sign_in_cookie import nonce_of, set_sign_in_cookie
from .web_proxy import Allowlist, ControlProxy, ProxyRefusal, read_json_body
from .web_session import (
    CSRF_HEADER,
    LoginLimiter,
    Session,
    SessionStore,
    cookie_name,
    csrf_matches,
)

LOGGER = logging.getLogger("tessera.web")
REPOSITORY = Path(__file__).resolve().parents[2]
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "::1")
TAILNET_RANGES = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)
API_PREFIX = "/web/api"
MAX_LOGIN_BYTES = 8 * 1024
MAX_SESSION_TTL = 7 * 24 * 3600
LOGIN_FAILED = "Sign-in failed. Check the control-plane credential and try again."

# Behind `tailscale serve` every browser shares one address, so this is looser than sign-in.
OAUTH_CALLBACK_LIMIT = 20
OAUTH_CALLBACK_TIMEOUT_SECONDS = 15.0
MAX_OAUTH_QUERY_BYTES = 8 * 1024
MAX_OAUTH_REPLY_BYTES = 64 * 1024
_OAUTH_STATE = re.compile(r"[\x21-\x7e]{1,512}")
_OAUTH_CODE = re.compile(r"[\x21-\x7e]{1,4096}")
_OAUTH_ERROR = re.compile(r"[\x20-\x7e]{1,256}")
# The same bytes for every outcome: the page never says whether a state or code was accepted.
OAUTH_CALLBACK_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Return to Tessera</title>
  <link rel="stylesheet" href="/style.css">
</head>
<body>
  <main>
    <h1>Return to Tessera</h1>
    <p>You can close this page. It does not show whether the sign-in succeeded.</p>
    <p>In Tessera, refresh your connections, then check the account and confirm it.
    Nothing is connected until you confirm. If no account appears, start the connection again.</p>
  </main>
</body>
</html>
"""

DESKTOP_ASSETS = (
    "style.css",
    "appearance.js",
    "renderer.mjs",
    "view-tools.mjs",
    "campaigns.mjs",
    "agents.mjs",
    "agent-autonomy-overview.mjs",
    "agent-memory-overview.mjs",
    "health.mjs",
    "inbox.mjs",
    "last-project.mjs",
    "mcp-connectors.mjs",
    "mcp-hub-health.mjs",
    "mcp-hub-posture.mjs",
    "physical-ai-overview.mjs",
    "plan-terms.mjs",
    "project-create.mjs",
    "project-glance.mjs",
    "trading.mjs",
    "trading-terms.mjs",
    "connection.mjs",
    "control-credential.mjs",
)
WEB_ASSETS = (
    "login.mjs",
    "web-bridge.mjs",
    "bridge-core.mjs",
    "bridge-methods.mjs",
    "web-shell.mjs",
    "mobile.css",
    "shims/node-crypto.mjs",
    "shims/buffer.mjs",
    "manifest.webmanifest",
    "icons/icon-192.png",
    "icons/icon-512.png",
    "icons/icon-maskable-512.png",
    "icons/apple-touch-icon-180.png",
)
MEDIA_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".png": "image/png",
    ".webmanifest": "application/manifest+json",
}

IMPORT_MAP = json.dumps(
    {"imports": {"node:crypto": "/web/shims/node-crypto.mjs"}}, separators=(",", ":")
)
VIEWPORT_ANCHOR = '<meta name="viewport" content="width=device-width, initial-scale=1">'
CSP_ANCHOR = re.compile(r'[ \t]*<meta http-equiv="Content-Security-Policy" content="[^"]*">\n')
STYLE_ANCHOR = '<link rel="stylesheet" href="style.css">'
RENDERER_ANCHOR = '<script type="module" src="renderer.mjs"></script>'
HEAD_ADDITIONS = f"""
  <link rel="stylesheet" href="/web/mobile.css">
  <link rel="icon" type="image/png" sizes="192x192" href="/web/icons/icon-192.png">
  <link rel="manifest" href="/web/manifest.webmanifest">
  <link rel="apple-touch-icon" sizes="180x180" href="/web/icons/apple-touch-icon-180.png">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-title" content="Tessera">
  <meta name="theme-color" content="#302039">
  <script type="importmap">{IMPORT_MAP}</script>"""

_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_NAME = re.compile(rf"{_HOST_LABEL}(?:\.{_HOST_LABEL})*")
_CONTROL_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,4096}")
_PROVIDER_TOKEN = re.compile(r"(?:salad|sld[_-]|sk[_-]|ai_gateway)", re.I)
_DURATION = re.compile(r"([1-9][0-9]{0,6})([smh]?)")


class ConfigError(ValueError):
    """A configuration the server refuses to start with."""


@dataclass(frozen=True)
class WebConfig:
    """Static serving configuration; nothing here is derived from a request."""

    host: str = "127.0.0.1"
    port: int = 8780
    upstream: str = "http://127.0.0.1:8765"
    public_origin: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    tls_cert: Path | None = None
    tls_key: Path | None = None
    tailscale_http: bool = False
    session_ttl: int = 12 * 3600
    session_idle: int = 30 * 60
    max_sessions: int = 8
    desktop_dir: Path = field(default=REPOSITORY / "desktop")
    web_dir: Path = field(default=REPOSITORY / "web")

    @property
    def tls(self) -> bool:
        return self.tls_cert is not None and self.tls_key is not None

    @property
    def secure(self) -> bool:
        """Whether browsers reach this server over HTTPS, from static configuration only."""
        return self.tls or (self.public_origin or "").lower().startswith("https://")

    @property
    def host_names(self) -> frozenset[str]:
        """Host names a request may carry (DNS-rebinding defence)."""
        names = {*LOOPBACK_NAMES, *(_plain_host(name) for name in self.allowed_hosts)}
        if self.public_origin is not None:
            names.add(_split_origin(self.public_origin, "--public-origin").hostname or "")
        return frozenset(names)

    @property
    def origins(self) -> frozenset[str]:
        """The exact ``Origin`` values accepted on unsafe requests."""
        if self.public_origin is not None:
            parts = _split_origin(self.public_origin, "--public-origin")
            return frozenset({_origin(parts.scheme, parts.hostname or "", parts.port)})
        scheme = "https" if self.tls else "http"
        return frozenset(_origin(scheme, name, self.port) for name in self.host_names)


def _plain_host(name: str) -> str:
    name = name.lower()
    return name[1:-1] if name.startswith("[") and name.endswith("]") else name


def _origin(scheme: str, host: str, port: int | None) -> str:
    shown = f"[{host}]" if ":" in host else host
    default = {"http": 80, "https": 443}[scheme]
    return f"{scheme}://{shown}" if port in (None, default) else f"{scheme}://{shown}:{port}"


def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(_plain_host(host))
    except ValueError:
        return None


def _is_loopback(host: str) -> bool:
    address = _address(host)
    return host.lower() == "localhost" if address is None else address.is_loopback


def _split_origin(value: str, flag: str) -> SplitResult:
    """Parse a bare ``scheme://host[:port]``; refuse anything that carries more."""
    problem = ConfigError(f"{flag} must be an http(s) origin without credentials, path or query")
    if "\\" in value or "?" in value or "#" in value or re.search(r"[\s\x00-\x1f\x7f]", value):
        raise problem
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise problem from None
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or "@" in parts.netloc
        or parts.netloc.endswith(":")
        or parts.path not in ("", "/")
        or port == 0
    ):
        raise problem
    return parts


def validate_upstream(value: str) -> str:
    """Return the fixed upstream base: HTTPS, or HTTP on loopback only."""
    parts = _split_origin(value, "--upstream")
    host = parts.hostname or ""
    if parts.scheme == "http" and not _is_loopback(host):
        raise ConfigError("--upstream must use HTTPS unless it is on loopback")
    return _origin(parts.scheme, host, parts.port)


def validate_bind(config: WebConfig) -> None:
    """Refuse an unsafe exposure before any socket opens."""
    host = config.host
    if not host or host != host.strip():
        raise ConfigError("--host must name one address")
    if not 1 <= config.port <= 65535:
        raise ConfigError("--port must be between 1 and 65535")
    if (config.tls_cert is None) != (config.tls_key is None):
        raise ConfigError("--tls-cert and --tls-key must be given together")
    for path in (config.tls_cert, config.tls_key):
        if path is not None and not path.is_file():
            raise ConfigError(f"TLS file not found: {path}")
    for name in config.allowed_hosts:
        if _address(name) is None and not _HOST_NAME.fullmatch(name.lower()):
            raise ConfigError("--allowed-host must be a concrete host name without a port")

    loopback = _is_loopback(host)
    if not loopback and not config.tls:
        address = _address(host)
        if address is not None and address.is_unspecified:
            raise ConfigError(f"binding every interface ({host}) needs --tls-cert and --tls-key")
        if not config.tailscale_http:
            raise ConfigError(
                f"binding {host} needs --tls-cert and --tls-key; or stay on loopback behind "
                "`tailscale serve` with --public-origin"
            )
        if address is None or not any(address in network for network in TAILNET_RANGES):
            raise ConfigError("--tailscale-http is only for a tailnet address of this machine")
    if not loopback and not config.allowed_hosts and config.public_origin is None:
        raise ConfigError("a non-loopback bind needs --allowed-host or --public-origin")

    if config.public_origin is not None:
        parts = _split_origin(config.public_origin, "--public-origin")
        if parts.scheme == "http":
            if config.tls:
                raise ConfigError("--public-origin must be https when TLS is configured")
            if not config.tailscale_http and not _is_loopback(parts.hostname or ""):
                raise ConfigError("--public-origin must use HTTPS outside loopback or a tailnet")
    if not 1 <= config.session_idle <= config.session_ttl <= MAX_SESSION_TTL:
        raise ConfigError("session limits must satisfy idle <= ttl <= 7 days")
    if not 1 <= config.max_sessions <= 64:
        raise ConfigError("--max-sessions must be between 1 and 64")
    validate_upstream(config.upstream)


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    if text.count(anchor) != 1:
        raise ConfigError(f"desktop/index.html must contain exactly one: {anchor}")
    return text.replace(anchor, replacement)


def build_index(source: str) -> str:
    """Derive the web page from ``desktop/index.html``; fail closed if any anchor moved."""
    page = _replace_once(
        source,
        VIEWPORT_ANCHOR,
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">',
    )
    page, removed = CSP_ANCHOR.subn("", page)
    if removed != 1 or "content-security-policy" in page.lower():
        raise ConfigError("desktop/index.html must contain exactly one CSP meta element")
    page = _replace_once(page, STYLE_ANCHOR, STYLE_ANCHOR + HEAD_ADDITIONS)
    return _replace_once(
        page,
        RENDERER_ANCHOR,
        '<script type="module" src="/web/web-bridge.mjs"></script>\n'
        f"  {RENDERER_ANCHOR}\n"
        '  <script type="module" src="/web/web-shell.mjs"></script>',
    )


def content_security_policy(page: str) -> str:
    """The response CSP, with the hash of the exact inline import map in ``page``."""
    blocks = re.findall(r'<script type="importmap">(.*?)</script>', page, re.S)
    if len(blocks) != 1:
        raise ConfigError("the web index must contain exactly one import map")
    digest = base64.b64encode(hashlib.sha256(blocks[0].encode("utf-8")).digest()).decode("ascii")
    return (
        f"default-src 'none'; script-src 'self' 'sha256-{digest}'; style-src 'self'; "
        "img-src 'self'; connect-src 'self'; manifest-src 'self'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    )


class WebGuardMiddleware:
    """Host, Origin and Fetch-Metadata checks, plus security headers on every response."""

    def __init__(
        self, app: ASGIApp, *, hosts: frozenset[str], origins: frozenset[str], csp: str
    ) -> None:
        self.app = app
        self.hosts = hosts
        self.origins = origins
        self.security_headers = {
            "Content-Security-Policy": csp,
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }

    def _refusal(self, scope: Scope) -> str | None:
        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        if len(hosts) != 1 or self._host_name(hosts[0]) not in self.hosts:
            return "Host is not allowed."
        origins = headers.getlist("origin")
        private = scope["path"].startswith(("/web/api", "/web/auth"))
        if scope["method"] not in ("GET", "HEAD") and not origins:
            return "Origin is required."
        if origins and (len(origins) != 1 or origins[0] not in self.origins):
            return "Origin is not allowed."
        if private and any(value != "same-origin" for value in headers.getlist("sec-fetch-site")):
            return "Cross-site requests are not allowed."
        return None

    @staticmethod
    def _host_name(value: str) -> str:
        match = re.fullmatch(r"(\[[0-9a-fA-F:.]+\]|[^:\[\]/@\s]+)(?::[0-9]{1,5})?", value)
        return _plain_host(match[1]) if match else ""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        started = False

        async def guarded_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                for name, value in self.security_headers.items():
                    headers[name] = value
                headers.setdefault("Cache-Control", "no-store")
            await send(message)

        refusal = self._refusal(scope)
        if refusal is not None:
            await _detail(403, refusal)(scope, receive, guarded_send)
            return
        try:
            await self.app(scope, receive, guarded_send)
        except Exception as error:
            # The type only: a message or traceback could quote request data.
            LOGGER.error("web request failed: %s", type(error).__name__)
            if started:
                raise RuntimeError("web response was interrupted") from None
            await _detail(500, "The web interface could not complete the request.")(
                scope, receive, guarded_send
            )


def _detail(status: int, detail: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


def _valid_control_token(token: object) -> bool:
    """The same shape as desktop's ``validControlToken``."""
    return (
        isinstance(token, str)
        and _CONTROL_TOKEN.fullmatch(token) is not None
        and _PROVIDER_TOKEN.match(token) is None
    )


def oauth_callback_query(raw: bytes) -> str | None:
    """The ``state`` and ``code`` to forward, or None when the provider reported an error.

    Other parameters are ignored, since providers add their own (``scope``, ``iss``). Anything
    missing, repeated, oversized or malformed raises ``ValueError``.
    """
    if len(raw) > MAX_OAUTH_QUERY_BYTES:
        raise ValueError("query is too long")
    pairs = parse_qsl(
        raw.decode("ascii"),
        keep_blank_values=True,
        strict_parsing=True,
        errors="strict",
        max_num_fields=32,
    )
    values = {key: value for key, value in pairs if key in ("state", "code", "error")}
    if len(values) != sum(key in values for key, _ in pairs):
        raise ValueError("a parameter is repeated")
    state, code, error = (values.get(key) for key in ("state", "code", "error"))
    if state is not None and not _OAUTH_STATE.fullmatch(state):
        raise ValueError("state is malformed")
    if error is not None:
        if code is not None or not _OAUTH_ERROR.fullmatch(error):
            raise ValueError("error is malformed")
        return None
    if state is None or code is None or not _OAUTH_CODE.fullmatch(code):
        raise ValueError("state and code are required")
    return urlencode({"state": state, "code": code})


class WebInterface:
    """Request handlers over the session store, the login limiter and the proxy."""

    def __init__(self, config: WebConfig, index: str, login: str, proxy: ControlProxy) -> None:
        self.config = config
        self.index = index
        self.login = login
        self.proxy = proxy
        self.sessions = SessionStore(config.session_ttl, config.session_idle, config.max_sessions)
        self.limiter = LoginLimiter()
        self.oauth_limiter = LoginLimiter(limit=OAUTH_CALLBACK_LIMIT)
        self.cookie = cookie_name(config.secure)

    def _session(self, request: Request) -> Session | None:
        return self.sessions.get(request.cookies.get(self.cookie))

    def _clear_cookie(self, response: Response) -> Response:
        response.delete_cookie(
            self.cookie, path="/", secure=self.config.secure, httponly=True, samesite="strict"
        )
        return response

    def _signed_out(self) -> Response:
        return self._clear_cookie(_detail(401, "Sign in again."))

    async def index_page(self, request: Request) -> Response:
        if self._session(request) is None:
            return RedirectResponse("/login", status_code=303)
        return Response(self.index, media_type="text/html")

    async def login_page(self, request: Request) -> Response:
        if self._session(request) is not None:
            return RedirectResponse("/", status_code=303)
        return Response(self.login, media_type="text/html")

    async def sign_in(self, request: Request) -> Response:
        peer = request.client.host if request.client else "unknown"
        attempt = self.limiter.reserve(peer)
        if attempt is None:
            return _detail(429, "Too many sign-in attempts. Wait a minute.", {"Retry-After": "60"})
        try:
            body = json.loads(await read_json_body(request, MAX_LOGIN_BYTES))
        except (ProxyRefusal, ValueError, RecursionError):
            return _detail(401, LOGIN_FAILED)
        token = body.get("token") if isinstance(body, dict) else None
        if not _valid_control_token(token):
            return _detail(401, LOGIN_FAILED)
        try:
            accepted = await self.proxy.accepts(token)
        except ProxyRefusal as refusal:
            # An unreachable control plane says nothing about the credential.
            self.limiter.release(peer, attempt)
            return _detail(refusal.status, refusal.detail)
        if not accepted:
            return _detail(401, LOGIN_FAILED)
        self.limiter.release(peer, attempt)
        previous = self._session(request)
        if previous is not None:
            self.sessions.revoke(previous)
        session_id, _ = self.sessions.create(token)
        response = JSONResponse({"status": "signed_in"})
        response.set_cookie(
            self.cookie,
            session_id,
            max_age=self.config.session_ttl,
            path="/",
            secure=self.config.secure,
            httponly=True,
            samesite="strict",
        )
        return response

    async def session_state(self, request: Request) -> Response:
        session = self._session(request)
        return self._signed_out() if session is None else JSONResponse({"csrf": session.csrf})

    async def sign_out(self, request: Request) -> Response:
        session = self._session(request)
        if session is None:
            return self._signed_out()
        if not csrf_matches(session, request.headers.get(CSRF_HEADER)):
            return _detail(403, "CSRF token is missing or wrong.")
        self.sessions.revoke(session)
        return self._clear_cookie(JSONResponse({"status": "signed_out"}))

    async def api(self, request: Request) -> Response:
        session = self._session(request)
        if session is None:
            return self._signed_out()
        if not csrf_matches(session, request.headers.get(CSRF_HEADER)):
            return _detail(403, "CSRF token is missing or wrong.")
        raw_path = request.scope.get("raw_path") or b""
        prefix = API_PREFIX.encode()
        if not raw_path.startswith(prefix + b"/"):
            return _detail(400, "Request path is not accepted.")
        try:
            reply = await self.proxy.forward(request, raw_path[len(prefix) :], session.token)
        except ProxyRefusal as refusal:
            return _detail(refusal.status, refusal.detail, refusal.headers)
        response = Response(reply.body, status_code=reply.status, headers=reply.headers)
        if reply.sign_in_cookie is not None:
            set_sign_in_cookie(response, reply.sign_in_cookie, secure=self.config.secure)
        if reply.status == 401:
            self.sessions.revoke(session)
            return self._clear_cookie(response)
        return response

    async def oauth_callback(self, request: Request) -> Response:
        """Hand a provider's one-time code to the control plane; authority stays with ``state``
        and the cookie of the browser that started the sign-in, the only one passed on.

        Unauthenticated: the provider's redirect is cross-site, so the strict session cookie is
        absent. The browser learns nothing about the outcome; the app reads it when signed in.
        """

        def page(status: int, headers: dict[str, str] | None = None) -> Response:
            return Response(
                OAUTH_CALLBACK_PAGE,
                status_code=status,
                media_type="text/html",
                headers={"Cache-Control": "no-store", **(headers or {})},
            )

        if request.method == "HEAD":  # Starlette adds HEAD to GET; it must not spend the code.
            return page(200)
        peer = request.client.host if request.client else "unknown"
        if self.oauth_limiter.reserve(peer) is None:
            return page(429, {"Retry-After": "60"})
        try:
            query = oauth_callback_query(request.scope.get("query_string", b""))
        except ValueError:
            return page(400)
        if query is None:
            return page(200)
        state = parse_qs(query)["state"][0]
        nonce = nonce_of(request.cookies, state)
        headers = {} if nonce is None else {"Cookie": f"{sign_in_cookie_name(state)}={nonce}"}
        try:
            async with asyncio.timeout(OAUTH_CALLBACK_TIMEOUT_SECONDS):
                status, _, _ = await self.proxy._send(
                    "GET", f"{OAUTH_CALLBACK_PATH}?{query}", headers, None, MAX_OAUTH_REPLY_BYTES
                )
        except (ProxyRefusal, TimeoutError):
            LOGGER.warning("OAuth callback could not be delivered to the control plane")
        else:
            if status >= 400:
                LOGGER.warning("control plane refused an OAuth callback: %d", status)
        return page(200)


def _asset_route(url: str, path: Path) -> Route:
    """One exact URL served from bytes read at startup; there is no directory serving."""
    content = path.read_bytes()
    etag = f'"{hashlib.sha256(content).hexdigest()}"'
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    media_type = MEDIA_TYPES[path.suffix]

    async def asset(request: Request) -> Response:
        known = request.headers.get("if-none-match", "")
        if etag in {item.strip().removeprefix("W/") for item in known.split(",")}:
            return Response(status_code=304, headers=headers)
        return Response(content, media_type=media_type, headers=headers)

    return Route(url, asset, methods=["GET"])


def create_web_app(
    config: WebConfig, upstream_transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    """Build the web interface; every configuration or asset problem raises ``ConfigError``."""
    validate_bind(config)
    try:
        index = build_index((config.desktop_dir / "index.html").read_text(encoding="utf-8"))
        login = (config.web_dir / "login.html").read_text(encoding="utf-8")
        allowlist = Allowlist.load(config.web_dir / "proxy-allowlist.json")
        assets = [
            *(_asset_route(f"/{name}", config.desktop_dir / name) for name in DESKTOP_ASSETS),
            *(_asset_route(f"/web/{name}", config.web_dir / name) for name in WEB_ASSETS),
        ]
    except OSError as error:
        raise ConfigError(f"web assets are missing: {error.filename}") from None
    except ConfigError:
        raise
    except (ValueError, KeyError, TypeError, re.error) as error:
        raise ConfigError(f"proxy-allowlist.json is malformed: {error}") from None
    csp = content_security_policy(index)
    proxy = ControlProxy(validate_upstream(config.upstream), allowlist, upstream_transport)
    web = WebInterface(config, index, login, proxy)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            web.sessions.clear()
            await proxy.aclose()

    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
        lifespan=lifespan,
        routes=[
            Route("/", web.index_page, methods=["GET"]),
            Route("/login", web.login_page, methods=["GET"]),
            Route(OAUTH_CALLBACK_PATH, web.oauth_callback, methods=["GET"]),
            Route("/web/auth/login", web.sign_in, methods=["POST"]),
            Route("/web/auth/session", web.session_state, methods=["GET"]),
            Route("/web/auth/logout", web.sign_out, methods=["POST"]),
            Route(
                API_PREFIX + "/{path:path}",
                web.api,
                methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            ),
            *assets,
        ],
    )
    app.state.web = web
    app.add_middleware(WebGuardMiddleware, hosts=config.host_names, origins=config.origins, csp=csp)
    return app


def _duration(value: str) -> int:
    match = _DURATION.fullmatch(value)
    if match is None:
        raise argparse.ArgumentTypeError("use a whole number with s, m or h, for example 30m")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[match[2]]


def _parser() -> argparse.ArgumentParser:
    env = os.environ
    parser = argparse.ArgumentParser(
        prog="python -m tessera_control.web_server",
        description="Serve the Tessera workspace to a browser in front of one control plane.",
    )
    parser.add_argument("--host", default=env.get("TESSERA_WEB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=env.get("TESSERA_WEB_PORT", "8780"))
    parser.add_argument(
        "--upstream", default=env.get("TESSERA_WEB_UPSTREAM", "http://127.0.0.1:8765")
    )
    parser.add_argument("--public-origin", help="external origin behind tailscale serve or a proxy")
    parser.add_argument("--allowed-host", action="append", default=[], help="repeatable")
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    parser.add_argument(
        "--tailscale-http", action="store_true", help="allow plain HTTP on a tailnet address only"
    )
    parser.add_argument("--session-ttl", type=_duration, default="12h")
    parser.add_argument("--session-idle", type=_duration, default="30m")
    parser.add_argument("--max-sessions", type=int, default=8)
    parser.add_argument("--desktop-dir", type=Path, default=REPOSITORY / "desktop")
    parser.add_argument("--web-dir", type=Path, default=REPOSITORY / "web")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Validate the configuration, then serve. Exit 2 means it was refused."""
    options: dict[str, Any] = vars(_parser().parse_args(argv))
    options["allowed_hosts"] = tuple(options.pop("allowed_host"))
    config = WebConfig(**options)
    try:
        app = create_web_app(config)
    except ConfigError as error:
        print(f"tessera-web: {error}", file=sys.stderr)
        return 2
    import uvicorn

    # One process: sessions live in memory. Forwarded headers are never trusted.
    uvicorn.run(
        app,
        host=_plain_host(config.host),
        port=config.port,
        proxy_headers=False,
        server_header=False,
        access_log=False,
        ws="none",
        limit_concurrency=128,
        timeout_graceful_shutdown=5,
        ssl_certfile=config.tls_cert,
        ssl_keyfile=config.tls_key,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

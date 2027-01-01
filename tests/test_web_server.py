"""Web interface: bind refusal, index derivation, sessions, CSRF, headers and the proxy."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import get_args

import httpx
import pytest
from fastapi.testclient import TestClient

from tessera_control import web_proxy, web_server
from tessera_control.agent_memory_records import DEFAULT_KIND_CAPS, Kind
from tessera_control.api import create_app
from tessera_control.store import initialize_state
from tessera_control.web_proxy import (
    MAX_ARTIFACT_BYTES,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    Allowlist,
    ProxyRefusal,
    checked_path,
    filtered_query,
)
from tessera_control.web_server import (
    DESKTOP_ASSETS,
    IMPORT_MAP,
    OAUTH_CALLBACK_LIMIT,
    OAUTH_CALLBACK_PAGE,
    RENDERER_ANCHOR,
    STYLE_ANCHOR,
    VIEWPORT_ANCHOR,
    WEB_ASSETS,
    ConfigError,
    WebConfig,
    build_index,
    create_web_app,
    main,
    validate_bind,
)
from tessera_control.web_session import LoginLimiter, SessionStore, csrf_matches

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "desktop/index.html").read_text(encoding="utf-8")
BASE = "http://127.0.0.1:8780"
PUBLIC = "https://tessera.example.test"
TOKEN = "T" * 43
CSRF = "X-Tessera-Web-CSRF"
IDENTITY = {"principal_id": "principal_owner", "org_id": "org_local", "kind": "local_owner"}


class Upstream:
    """A recording control plane that authenticates only ``TOKEN``."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, httpx.Response | Exception] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.routes.get(request.url.path)
        if isinstance(reply, Exception):
            raise reply
        if reply is not None:
            return reply
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"detail": "no"})
        return httpx.Response(200, json=IDENTITY if request.url.path == "/me" else {"ok": True})


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


def browser(upstream, base: str = BASE, **options) -> TestClient:
    app = create_web_app(WebConfig(**options), httpx.MockTransport(upstream))
    return TestClient(app, base_url=base, follow_redirects=False)


def sign_in(client: TestClient, token: str = TOKEN, origin: str = BASE) -> httpx.Response:
    return client.post("/web/auth/login", json={"token": token}, headers={"Origin": origin})


def signed_in(upstream, **options) -> tuple[TestClient, dict[str, str]]:
    """A signed-in client and the headers its page would send."""
    client = browser(upstream, **options)
    assert sign_in(client).status_code == 200
    csrf = client.get("/web/auth/session").json()["csrf"]
    upstream.requests.clear()
    return client, {CSRF: csrf, "Origin": BASE}


# --- Bind and upstream validation -------------------------------------------------------


@pytest.fixture
def tls(tmp_path: Path) -> dict[str, Path]:
    for name in ("cert.pem", "key.pem"):
        (tmp_path / name).write_text("placeholder")
    return {"tls_cert": tmp_path / "cert.pem", "tls_key": tmp_path / "key.pem"}


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_loopback_bind_is_accepted(host):
    validate_bind(WebConfig(host=host))


@pytest.mark.parametrize(
    "options",
    [
        {"host": "192.168.1.5", "allowed_hosts": ("lab.example",)},
        {"host": "0.0.0.0", "allowed_hosts": ("lab.example",)},
        {"host": "::", "allowed_hosts": ("lab.example",)},
        {"host": "0.0.0.0", "allowed_hosts": ("lab.example",), "tailscale_http": True},
        {"host": "192.168.1.5", "allowed_hosts": ("lab.example",), "tailscale_http": True},
        {"host": "lab.example", "allowed_hosts": ("lab.example",), "tailscale_http": True},
        {"host": "100.128.0.1", "allowed_hosts": ("lab.example",), "tailscale_http": True},
        {"host": "100.64.0.9", "allowed_hosts": ("100.64.0.9",)},
        {"host": "100.64.0.9", "tailscale_http": True},
        {"host": ""},
        {"port": 0},
        {"allowed_hosts": ("*",)},
        {"allowed_hosts": ("lab.example:443",)},
        {"public_origin": "http://lab.example"},
        {"public_origin": "https://lab.example/path"},
        {"public_origin": "https://user@lab.example"},
        {"session_ttl": 60, "session_idle": 61},
        {"max_sessions": 0},
        {"tls_cert": Path("cert-without-key.pem")},
    ],
)
def test_unsafe_configuration_is_refused(options):
    with pytest.raises(ConfigError):
        validate_bind(WebConfig(**options))


@pytest.mark.parametrize("host", ["100.64.0.9", "fd7a:115c:a1e0::9"])
def test_tailscale_http_accepts_only_tailnet_addresses(host):
    validate_bind(WebConfig(host=host, allowed_hosts=(host,), tailscale_http=True))


def test_tls_allows_other_interfaces_only_with_a_named_host(tls):
    validate_bind(WebConfig(host="0.0.0.0", allowed_hosts=("lab.example",), **tls))
    validate_bind(WebConfig(host="192.168.1.5", public_origin="https://lab.example", **tls))
    with pytest.raises(ConfigError, match="allowed-host"):
        validate_bind(WebConfig(host="0.0.0.0", **tls))
    with pytest.raises(ConfigError, match="https"):
        validate_bind(WebConfig(public_origin="http://localhost", **tls))


@pytest.mark.parametrize(
    "value",
    [
        "http://control.example",
        "https://control.example/api",
        "https://control.example?x=1",
        "https://control.example?",
        "https://control.example#x",
        "https://user:pass@control.example",
        "ftp://127.0.0.1",
        "https://control.example:99999",
        "https://control.example\\@evil.example",
        "https://control.example\n",
        "127.0.0.1:8765",
    ],
)
def test_bad_upstream_is_refused(value):
    with pytest.raises(ConfigError):
        validate_bind(WebConfig(upstream=value))


def test_main_refuses_with_exit_2_before_serving(monkeypatch, capsys):
    monkeypatch.setattr("uvicorn.run", lambda *_, **__: pytest.fail("must not serve"))
    assert main(["--host", "0.0.0.0", "--allowed-host", "lab.example"]) == 2
    assert "needs --tls-cert" in capsys.readouterr().err


def test_main_serves_one_process_and_never_trusts_forwarded_headers(monkeypatch):
    seen = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **options: seen.update(options, app=app))
    assert main(["--public-origin", PUBLIC, "--session-ttl", "2h", "--session-idle", "5m"]) == 0
    assert (seen["host"], seen["port"]) == ("127.0.0.1", 8780)
    assert seen["proxy_headers"] is False and seen["access_log"] is False
    sessions = seen["app"].state.web.sessions
    assert (sessions.ttl, sessions.idle, sessions.max_sessions) == (7200, 300, 8)


# --- Index derivation -------------------------------------------------------------------


def test_index_is_derived_from_the_real_desktop_page():
    page = build_index(INDEX)
    for added in (
        "viewport-fit=cover",
        'href="/web/mobile.css"',
        'rel="icon"',
        'rel="manifest"',
        'rel="apple-touch-icon"',
        'name="apple-mobile-web-app-capable"',
        'name="apple-mobile-web-app-title"',
        'name="theme-color"',
        '<script type="importmap">',
        'src="/web/web-bridge.mjs"',
        'src="/web/web-shell.mjs"',
    ):
        assert page.count(added) == 1, added
    assert "Content-Security-Policy" not in page
    assert page.index("importmap") < page.index("web-bridge.mjs")
    assert page.index("web-bridge.mjs") < page.index('src="renderer.mjs"')
    assert page.index('src="renderer.mjs"') < page.index("web-shell.mjs")
    # Everything else is the desktop page: the body differs only by the two scripts.
    body = page[page.index("<body>") :]
    body = re.sub(r'\s*<script type="module" src="/web/[a-z-]+\.mjs"></script>', "", body)
    assert re.sub(r"\s+", " ", body) == re.sub(r"\s+", " ", INDEX[INDEX.index("<body>") :])


@pytest.mark.parametrize(
    "anchor",
    [VIEWPORT_ANCHOR, 'http-equiv="Content-Security-Policy"', STYLE_ANCHOR, RENDERER_ANCHOR],
)
def test_a_missing_or_repeated_anchor_fails_closed(anchor):
    assert INDEX.count(anchor) == 1
    line = next(line for line in INDEX.splitlines(keepends=True) if anchor in line)
    for source in (INDEX.replace(line, ""), INDEX.replace(line, line * 2)):
        with pytest.raises(ConfigError):
            build_index(source)


def test_missing_assets_stop_startup(tmp_path):
    with pytest.raises(ConfigError, match="assets are missing"):
        create_web_app(WebConfig(web_dir=tmp_path))


# --- Security headers and static files --------------------------------------------------


def test_security_headers_are_on_every_response(upstream):
    client, headers = signed_in(upstream)
    page = client.get("/")
    import_map = re.search(r'<script type="importmap">(.*?)</script>', page.text, re.S)[1]
    assert json.loads(import_map) == json.loads(IMPORT_MAP)
    digest = base64.b64encode(hashlib.sha256(import_map.encode()).digest()).decode()
    expected = (
        f"default-src 'none'; script-src 'self' 'sha256-{digest}'; style-src 'self'; "
        "img-src 'self'; connect-src 'self'; manifest-src 'self'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    )
    upstream.routes["/recovery"] = httpx.Response(500, json={"detail": "x"})
    responses = {
        "index": page,
        "login": browser(upstream).get("/login"),
        "redirect": browser(upstream).get("/"),
        "static": client.get("/style.css"),
        "session": client.get("/web/auth/session"),
        "api": client.get("/web/api/me", headers=headers),
        "upstream error": client.get("/web/api/recovery", headers=headers),
        "not found": client.get("/openapi.json"),
        "docs": client.get("/docs"),
        "wrong method": client.post("/", headers={"Origin": BASE}),
        "bad host": client.get("/", headers={"Host": "evil.example"}),
    }
    for name, response in responses.items():
        assert response.headers["content-security-policy"] == expected, name
        assert response.headers["x-frame-options"] == "DENY", name
        assert response.headers["x-content-type-options"] == "nosniff", name
        assert response.headers["referrer-policy"] == "no-referrer", name
        cache = "no-cache" if name == "static" else "no-store"
        assert response.headers["cache-control"] == cache, name
    assert responses["not found"].status_code == responses["docs"].status_code == 404


def test_an_internal_failure_is_generic_and_still_has_headers(upstream, monkeypatch, caplog):
    client = browser(upstream)
    monkeypatch.setattr(
        client.app.state.web.sessions, "get", lambda _: (_ for _ in ()).throw(KeyError(TOKEN))
    )
    response = client.get("/")
    assert response.status_code == 500
    assert response.headers["x-frame-options"] == "DENY"
    assert TOKEN not in response.text + caplog.text


def test_only_mapped_files_are_served_with_etags(upstream):
    client = browser(upstream)
    for name in DESKTOP_ASSETS:
        assert client.get(f"/{name}").content == (ROOT / "desktop" / name).read_bytes()
    for name in WEB_ASSETS:
        assert client.get(f"/web/{name}").content == (ROOT / "web" / name).read_bytes()
    for name in (
        "plan-terms.mjs",
        "project-create.mjs",
        "project-glance.mjs",
        "inbox.mjs",
        "last-project.mjs",
        "trading.mjs",
        "trading-terms.mjs",
        "mcp-connectors.mjs",
        "mcp-hub-health.mjs",
        "mcp-hub-posture.mjs",
        "physical-ai-overview.mjs",
        "agent-autonomy-overview.mjs",
        "agent-memory-overview.mjs",
    ):
        module = client.get(f"/{name}")
        assert module.status_code == 200, name
        assert module.headers["content-type"].startswith("text/javascript"), name
    first = client.get("/connection.mjs")
    assert first.headers["content-type"].startswith("text/javascript")
    again = client.get("/connection.mjs", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304 and again.content == b""
    for path in ("/main.mjs", "/index.html", "/package.json", "/web/proxy-allowlist.json", "/web/"):
        assert client.get(path).status_code == 404, path


# --- Login and sessions -----------------------------------------------------------------


def test_login_sets_a_strict_http_only_cookie(upstream):
    client = browser(upstream)
    assert client.get("/").headers["location"] == "/login"
    response = sign_in(client)
    cookie = response.headers["set-cookie"].lower()
    assert cookie.startswith("tessera_web=")
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert "secure" not in cookie and "domain" not in cookie
    assert client.get("/").status_code == 200
    assert client.get("/login").headers["location"] == "/"


def test_https_configuration_uses_the_secure_host_cookie(upstream):
    client = browser(upstream, base=PUBLIC, public_origin=PUBLIC)
    cookie = sign_in(client, origin=PUBLIC).headers["set-cookie"]
    assert cookie.startswith("__Host-tessera_web=") and "; secure" in cookie.lower()
    assert client.get("/").status_code == 200


def test_forwarded_headers_never_change_the_cookie_or_the_peer(upstream):
    client = browser(upstream)
    for attempt in range(5):
        headers = {"Origin": BASE, "X-Forwarded-For": f"10.0.0.{attempt}"}
        client.post("/web/auth/login", json={"token": "short"}, headers=headers)
    headers = {"Origin": BASE, "X-Forwarded-For": "10.0.0.99", "X-Forwarded-Proto": "https"}
    assert client.post("/web/auth/login", json={"token": TOKEN}, headers=headers).status_code == 429
    other = browser(upstream)
    cookie = other.post("/web/auth/login", json={"token": TOKEN}, headers=headers)
    assert "secure" not in cookie.headers["set-cookie"].lower()


def test_login_failures_are_uniform(upstream):
    bodies = [
        {"token": "W" * 43},
        {"token": "short"},
        {"token": "sk_" + "a" * 60},
        {"token": 7},
        [],
    ]
    seen = set()
    for body in bodies:
        response = browser(upstream).post("/web/auth/login", json=body, headers={"Origin": BASE})
        assert response.status_code == 401
        assert "set-cookie" not in response.headers
        seen.add(response.text)
    upstream.routes["/me"] = httpx.Response(200, json={"principal_id": "only"})
    seen.add(sign_in(browser(upstream)).text)
    assert len(seen) == 1


def test_login_is_rate_limited_after_five_failures(upstream):
    client = browser(upstream)
    for _ in range(5):
        assert sign_in(client, "W" * 43).status_code == 401
    probes = len(upstream.requests)
    limited = sign_in(client)
    assert limited.status_code == 429 and limited.headers["retry-after"] == "60"
    assert len(upstream.requests) == probes


def test_an_unreachable_control_plane_is_not_a_failed_guess(upstream):
    client = browser(upstream)
    upstream.routes["/me"] = httpx.ConnectError("secret-host refused")
    for _ in range(7):
        response = sign_in(client)
        assert response.status_code == 502 and "secret-host" not in response.text
    del upstream.routes["/me"]
    assert sign_in(client).status_code == 200


def test_an_untrusted_upstream_host_is_explained(upstream):
    upstream.routes["/me"] = httpx.Response(400, text="Invalid host header")
    client = browser(upstream)
    for _ in range(6):  # Not a failed guess either.
        reply = sign_in(client)
        assert reply.status_code == 502
        assert "--trusted-host" in reply.json()["detail"]
        assert "Invalid host header" not in reply.text


def test_login_limiter_counts_attempts_per_peer_and_expires():
    now = [0.0]
    limiter = LoginLimiter(clock=lambda: now[0])
    stamps = [limiter.reserve("a") for _ in range(5)]
    assert None not in stamps and limiter.reserve("a") is None
    assert limiter.reserve("b") is not None
    limiter.release("a", stamps[0])
    assert limiter.reserve("a") is not None and limiter.reserve("a") is None
    now[0] = 60.0
    assert limiter.reserve("a") is not None


def test_the_token_never_leaves_the_server(upstream, caplog):
    caplog.set_level(logging.DEBUG)
    client = browser(upstream)
    responses = [sign_in(client), client.get("/"), client.get("/web/auth/session")]
    csrf = responses[-1].json()["csrf"]
    responses.append(client.get("/web/api/me", headers={CSRF: csrf}))
    upstream.routes["/recovery"] = httpx.ConnectError(TOKEN)
    responses.append(client.get("/web/api/recovery", headers={CSRF: csrf}))
    for response in responses:
        assert TOKEN not in response.text and TOKEN not in str(response.headers)
    assert TOKEN not in caplog.text
    session_id = client.cookies["tessera_web"]
    sessions = client.app.state.web.sessions
    assert session_id not in sessions._sessions
    assert TOKEN not in repr(sessions._sessions) and csrf not in repr(sessions._sessions)


def test_sessions_expire_when_idle_or_old_and_evict_the_oldest():
    now = [0.0]
    store = SessionStore(ttl=100, idle=30, max_sessions=2, clock=lambda: now[0])
    first, _ = store.create(TOKEN)
    for now[0] in (29.0, 58.0, 87.0):
        assert store.get(first) is not None
    now[0] = 100.0
    assert store.get(first) is None, "absolute expiry applies to an active session"
    second, session = store.create(TOKEN)
    now[0] = 130.0
    assert store.get(second) is None, "idle expiry"
    ids = []
    for now[0] in (200.0, 201.0, 202.0):
        ids.append(store.create(TOKEN)[0])
    assert [store.get(value) is not None for value in ids] == [False, True, True]
    assert len(store) == 2
    assert csrf_matches(session, session.csrf)
    assert not csrf_matches(session, None) and not csrf_matches(session, "\u00e9")


def test_a_new_login_replaces_the_browsers_session(upstream):
    client, _ = signed_in(upstream)
    old = client.cookies["tessera_web"]
    assert sign_in(client).status_code == 200
    sessions = client.app.state.web.sessions
    assert sessions.get(old) is None and len(sessions) == 1


def test_logout_revokes_the_session(upstream):
    client, headers = signed_in(upstream)
    session_id = client.cookies["tessera_web"]
    assert client.post("/web/auth/logout", headers={"Origin": BASE}).status_code == 403
    assert client.post("/web/auth/logout", headers=headers).status_code == 200
    client.cookies.set("tessera_web", session_id)
    assert client.get("/web/api/me", headers=headers).status_code == 401
    assert client.get("/").headers["location"] == "/login"
    assert upstream.requests == []


def test_an_upstream_401_ends_the_session(upstream):
    client, headers = signed_in(upstream)
    upstream.routes["/projects"] = httpx.Response(401, json={"detail": "revoked"})
    response = client.get("/web/api/projects", headers=headers)
    assert response.status_code == 401 and "max-age=0" in response.headers["set-cookie"].lower()
    assert len(client.app.state.web.sessions) == 0


# --- CSRF, Origin, Fetch Metadata and Host ----------------------------------------------


def test_every_api_request_needs_the_csrf_header(upstream):
    client, headers = signed_in(upstream)
    for value in (None, "", "wrong", headers[CSRF] + "x"):
        sent = {} if value is None else {CSRF: value}
        assert client.get("/web/api/me", headers=sent).status_code == 403
        sent |= {"Origin": BASE, "Idempotency-Key": "k"}
        assert client.post("/web/api/projects", json={}, headers=sent).status_code == 403
    assert upstream.requests == []


@pytest.mark.parametrize(
    "change",
    [
        {"Origin": None},
        {"Origin": "null"},
        {"Origin": "https://evil.example"},
        {"Origin": "https://127.0.0.1:8780"},
        {"Origin": "http://127.0.0.1:9999"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Host": "evil.example"},
        {"Host": "127.0.0.1.evil.example:8780"},
    ],
)
def test_cross_site_posts_are_refused(upstream, change):
    client, headers = signed_in(upstream)
    sent = {**headers, "Idempotency-Key": "k", "Sec-Fetch-Site": "same-origin", **change}
    sent = {name: value for name, value in sent.items() if value is not None}
    assert client.post("/web/api/projects", json={}, headers=sent).status_code == 403
    login = {name: value for name, value in sent.items() if name != CSRF}
    refused = client.post("/web/auth/login", json={"token": TOKEN}, headers=login)
    assert refused.status_code == 403
    assert upstream.requests == []


def test_cross_site_reads_are_refused(upstream):
    client, headers = signed_in(upstream)
    for change in ({"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://evil.example"}):
        assert client.get("/web/api/me", headers={**headers, **change}).status_code == 403
        assert client.get("/web/auth/session", headers=change).status_code == 403


def test_a_public_origin_is_the_only_accepted_origin(upstream):
    client = browser(upstream, base=PUBLIC, public_origin=PUBLIC + ":443/")
    assert sign_in(client, origin=BASE).status_code == 403
    assert sign_in(client, origin=PUBLIC).status_code == 200


# --- MCP OAuth callback -----------------------------------------------------------------

CALLBACK = "/mcp-oauth/callback"


def assert_constant_page(response: httpx.Response, status: int) -> None:
    assert response.status_code == status
    assert response.text == OAUTH_CALLBACK_PAGE
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "set-cookie" not in response.headers and "location" not in response.headers


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ("st4te-value", "4/0Ab_code+with=reserved&chars#%"),
        ("<script>alert(1)</script>", '"><img/src=x/onerror=alert(2)>'),
    ],
)
def test_oauth_callback_forwards_only_state_and_code_without_a_session(upstream, state, code):
    upstream.routes[CALLBACK] = httpx.Response(
        200, text="upstream-secret", headers={"Set-Cookie": "leak=1"}
    )
    client = browser(upstream)
    response = client.get(
        CALLBACK,
        params={"state": state, "code": code, "scope": "a b", "iss": "https://idp.example"},
        headers={"Sec-Fetch-Site": "cross-site", "Authorization": "Bearer x", "Cookie": "a=b"},
    )
    assert_constant_page(response, 200)
    for secret in (state, code, "upstream-secret"):
        assert secret not in response.text
    [sent] = upstream.requests
    assert (sent.method, sent.url.path) == ("GET", CALLBACK)
    assert sent.url.host == "127.0.0.1" and sent.url.port == 8765
    assert sent.url.params.multi_items() == [("state", state), ("code", code)]
    assert "authorization" not in sent.headers and "cookie" not in sent.headers


def test_oauth_callback_is_rate_limited_per_peer(upstream):
    client = browser(upstream)
    upstream.routes[CALLBACK] = httpx.Response(200)
    for attempt in range(OAUTH_CALLBACK_LIMIT):
        # Malformed requests count too, and a forwarded address does not change the peer.
        query = "state=s&code=c" if attempt % 2 else "state=s"
        headers = {"X-Forwarded-For": f"10.0.0.{attempt}"}
        assert client.get(f"{CALLBACK}?{query}", headers=headers).status_code != 429
    sent = len(upstream.requests)
    limited = client.get(f"{CALLBACK}?state=s&code=c")
    assert_constant_page(limited, 429)
    assert limited.headers["retry-after"] == "60"
    assert len(upstream.requests) == sent
    other = TestClient(client.app, base_url=BASE, client=("192.0.2.7", 1))
    assert other.get(f"{CALLBACK}?state=s&code=c").status_code == 200
    # Sign-in keeps its own budget.
    assert sign_in(client).status_code == 200


@pytest.mark.parametrize(
    "query",
    [
        "",
        "state=s",
        "code=c",
        "state=&code=c",
        "state=s&code=",
        "state=s&state=t&code=c",
        "state=s&code=c&code=d",
        "state=s&code=c&error=denied",
        "state=s&error=",
        "error=" + "e" * 257,
        "state=" + "s" * 513 + "&code=c",
        "state=s&code=" + "c" * 4097,
        "state=s&code=c&pad=" + "p" * 8192,
        "state=s&code=c" + "&x=1" * 32,
        "state=s&code=a%0d%0ab",
        "state=s%00&code=c",
        "state=s&code=%ff",
        "state=s&code=%C3%A9",
        "state=s&code=c&bare",
    ],
)
def test_oauth_callback_refuses_bad_parameters(upstream, query):
    assert_constant_page(browser(upstream).get(f"{CALLBACK}?{query}"), 400)
    assert upstream.requests == []


def test_oauth_callback_accepts_the_largest_parameters(upstream):
    upstream.routes[CALLBACK] = httpx.Response(200)
    query = "state=" + "s" * 512 + "&code=" + "c" * 4096
    assert_constant_page(browser(upstream).get(f"{CALLBACK}?{query}"), 200)
    assert len(upstream.requests) == 1


def test_oauth_callback_does_not_forward_provider_errors_or_head(upstream):
    client = browser(upstream)
    params = {"state": "s", "error": "<b>access_denied</b>", "error_description": "<i>no</i>"}
    assert_constant_page(client.get(CALLBACK, params=params), 200)
    assert client.head(f"{CALLBACK}?state=s&code=c").status_code == 200
    assert client.post(f"{CALLBACK}?state=s&code=c", headers={"Origin": BASE}).status_code == 405
    assert upstream.requests == []


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(400, json={"detail": "secret-detail"}),
        httpx.Response(500, text="secret-detail"),
        httpx.Response(302, headers={"Location": "http://127.0.0.1:8765/secret-detail"}),
        httpx.Response(200, content=b"secret-detail" * 10_000),
        httpx.ConnectError("secret-detail refused"),
        httpx.ReadTimeout("secret-detail"),
    ],
)
def test_oauth_callback_hides_upstream_failures(upstream, caplog, reply):
    caplog.set_level(logging.DEBUG, logger="tessera.web")
    upstream.routes[CALLBACK] = reply
    response = browser(upstream).get(f"{CALLBACK}?state=st4te&code=c0de")
    assert_constant_page(response, 200)
    assert "secret-detail" not in str(response.headers)
    assert len(upstream.requests) == 1, "never retried and redirects are never followed"
    logged = [record.getMessage() for record in caplog.records if record.name == "tessera.web"]
    assert len(logged) == 1
    assert not any(value in logged[0] for value in ("secret-detail", "st4te", "c0de"))


def test_oauth_callback_has_a_total_deadline(monkeypatch):
    monkeypatch.setattr(web_server, "OAUTH_CALLBACK_TIMEOUT_SECONDS", 0.01)

    async def stalled(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        raise AssertionError("the deadline did not apply")

    assert_constant_page(browser(stalled).get(f"{CALLBACK}?state=s&code=c"), 200)


def test_oauth_callback_is_not_a_proxy_route(upstream):
    document = json.loads((ROOT / "web/proxy-allowlist.json").read_text(encoding="utf-8"))
    assert all("mcp-oauth/" not in route["path"] for route in document["routes"])
    client, headers = signed_in(upstream)
    response = client.get(f"/web/api{CALLBACK}?state=s&code=c", headers=headers)
    assert response.status_code == 404 and upstream.requests == []


# --- Proxy ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        b"/projects/../credentials",
        b"/projects/./x",
        b"//projects",
        b"/projects//x",
        b"/projects\\x",
        b"/projects/%2e%2e/credentials",
        b"/projects/%2E",
        b"/projects%2fx",
        b"/projects%2Fx",
        b"/projects%5cx",
        b"/projects%0d%0aHost:x",
        b"/projects%00",
        b"/projects\r\n",
        b"/projects\xc3\xa9",
        b"/projects?x",
        b"projects",
        b"/" + b"a" * 2048,
    ],
)
def test_ambiguous_paths_are_refused(raw):
    with pytest.raises(ProxyRefusal) as refusal:
        checked_path(raw)
    assert refusal.value.status == 400


def test_encoded_traversal_is_refused_over_http(upstream):
    client, headers = signed_in(upstream)
    for path in ("/projects/%2e%2e/credentials", "/projects%2f..%2fcredentials", "//projects"):
        assert client.get("/web/api" + path, headers=headers).status_code == 400, path
    assert upstream.requests == []


def test_routes_outside_the_allowlist_are_refused(upstream):
    client, headers = signed_in(upstream)
    post = {**headers, "Idempotency-Key": "k"}
    record = "/admin/projects/p/records/admin_1/enrollment"
    for path in ("/credentials", "/operator/audit", "/worker/leases", "/health", record):
        assert client.get("/web/api" + path, headers=headers).status_code == 404, path
        assert client.post("/web/api" + path, json={}, headers=post).status_code == 404, path
    wrong = client.put("/web/api/projects", json={}, headers=post)
    assert wrong.status_code == 405 and wrong.headers["allow"] == "GET, POST"
    assert client.delete("/web/api/projects", headers=post).status_code == 405
    assert upstream.requests == []


def test_only_listed_query_keys_are_forwarded(upstream):
    client, headers = signed_in(upstream)
    assert client.get("/web/api/projects?offset=0&limit=5", headers=headers).status_code == 200
    assert upstream.requests[-1].url.query == b"offset=0&limit=5"
    count = len(upstream.requests)
    for query in ("debug=1", "limit=5&limit=6", "limit=5&x=1", "limit=a%26x%3D1", "limit"):
        response = client.get(f"/web/api/projects?{query}", headers=headers)
        assert response.status_code == 400, query
    assert len(upstream.requests) == count


INBOX_ITEM = "/inbox/agent_question%3Ap1~run%3A1~q.1"


def test_inbox_reads_and_commands_are_forwarded(upstream):
    client, headers = signed_in(upstream)
    cursor = "YWJj" * 60 + "YQ=="
    for path in ("/inbox", "/projects/p1/inbox"):
        query = f"include_snoozed=false&cursor={cursor.replace('=', '%3D')}&limit=50"
        assert client.get(f"/web/api{path}?{query}", headers=headers).status_code == 200
        assert upstream.requests[-1].url.path == path
        assert upstream.requests[-1].url.params["cursor"] == cursor
    for verb in ("acknowledge", "snooze", "decide"):
        response = client.post(
            f"/web/api{INBOX_ITEM}/{verb}",
            headers={**headers, "Idempotency-Key": "key-1"},
            json={},
        )
        assert response.status_code == 200, verb
        assert upstream.requests[-1].url.raw_path == f"{INBOX_ITEM}/{verb}".encode()
        assert upstream.requests[-1].headers["idempotency-key"] == "key-1"


@pytest.mark.parametrize("query", ["cursor=", "cursor=a%26b", "cursor=a===", "state=open"])
def test_a_malformed_inbox_query_is_refused(upstream, query):
    client, headers = signed_in(upstream)
    assert client.get(f"/web/api/inbox?{query}", headers=headers).status_code == 400
    assert upstream.requests == []


FINAL_RETURN = f"/trading/data/secmaster/securities/sm_{'3' * 16}/final-return"


@pytest.mark.parametrize("name", ["conservative-total-loss", "a", "p" + "0_-" * 21])
@pytest.mark.parametrize("separator", ["@", "%40"])
def test_a_policy_ref_is_forwarded_to_final_return(upstream, name, separator):
    client, headers = signed_in(upstream)
    digest = "0123456789abcdef" * 4
    query = f"as_of=2026-01-02T03:04:05Z&policy_ref={name}{separator}{digest}"
    response = client.get(f"/web/api{FINAL_RETURN}?{query}", headers=headers)
    assert response.status_code == 200
    assert upstream.requests[-1].url.path == FINAL_RETURN
    assert dict(upstream.requests[-1].url.params) == {
        "as_of": "2026-01-02T03:04:05Z",
        "policy_ref": f"{name}@{digest}",
    }


def test_the_longest_policy_ref_is_129_characters():
    route = Allowlist.load(ROOT / "web/proxy-allowlist.json").match("GET", FINAL_RETURN)
    longest = "p" * 64 + "@" + "a" * 64
    assert len(longest) == 129
    assert filtered_query(route, f"policy_ref={longest}".encode()) == (
        f"policy_ref={'p' * 64}%40{'a' * 64}"
    )
    with pytest.raises(ProxyRefusal):
        filtered_query(route, f"policy_ref=p{longest}".encode())


@pytest.mark.parametrize(
    "value",
    [
        "",
        "base",
        "a" * 64,
        "base" + "a" * 64,
        "@" + "a" * 64,
        "base@",
        "base@" + "a" * 63,
        "base@" + "a" * 65,
        "base@" + "g" * 64,
        "base@" + "A" * 64,
        "Base@" + "a" * 64,
        "1base@" + "a" * 64,
        "ba.se@" + "a" * 64,
        "ba%20se@" + "a" * 64,
        "ba%26x%3D1@" + "a" * 64,
        "ba%2Fse@" + "a" * 64,
        "base@@" + "a" * 64,
        "base@" + "a" * 64 + "%0A",
        "p" * 65 + "@" + "a" * 64,
    ],
)
def test_a_malformed_policy_ref_is_refused(upstream, value):
    client, headers = signed_in(upstream)
    response = client.get(f"/web/api{FINAL_RETURN}?policy_ref={value}", headers=headers)
    assert response.status_code == 400
    assert upstream.requests == []


@pytest.mark.parametrize(
    "target",
    [
        f"{FINAL_RETURN}?as_of=base@{'a' * 64}",
        f"{FINAL_RETURN}?plan_pin_digest=base@{'a' * 64}",
        f"{FINAL_RETURN}?plan_pin_digest={'a' * 129}",
        f"/projects?limit=base%40{'a' * 64}",
        f"/projects?policy_ref=base@{'a' * 64}",
    ],
)
def test_the_policy_ref_format_is_accepted_for_no_other_key_or_route(upstream, target):
    client, headers = signed_in(upstream)
    assert client.get(f"/web/api{target}", headers=headers).status_code == 400
    assert upstream.requests == []


def test_request_headers_are_rebuilt(upstream):
    client, headers = signed_in(upstream)
    client.post(
        "/web/api/projects",
        json={"name": "Pilot"},
        headers={
            **headers,
            "Idempotency-Key": "key-1",
            "Authorization": "Bearer attacker",
            "X-Tessera-Automation": "desktop-owner",
            "X-Tessera-Delegation": "delegation",
            "X-Forwarded-For": "10.0.0.1",
            "Connection": "keep-alive, X-Custom",
            "X-Custom": "1",
        },
    )
    sent = upstream.requests[-1]
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"
    assert sent.headers["host"] == "127.0.0.1:8765"
    assert sent.headers["idempotency-key"] == "key-1"
    assert sent.headers["x-tessera-automation"] == "desktop-owner"
    assert json.loads(sent.content) == {"name": "Pilot"}
    for name in ("origin", "cookie", "x-tessera-delegation", "x-forwarded-for", "x-custom", CSRF):
        assert name not in sent.headers, name


def test_removing_a_project_module_is_forwarded_as_a_keyed_command(upstream):
    client, headers = signed_in(upstream)
    path = "/projects/project_1/modules/tessera.trading"
    keyed = {**headers, "Idempotency-Key": "k"}
    assert client.request("DELETE", "/web/api" + path, json={}, headers=keyed).status_code == 200
    sent = upstream.requests[-1]
    assert (sent.method, sent.url.path) == ("DELETE", path)
    assert sent.headers["idempotency-key"] == "k"
    count = len(upstream.requests)
    without_csrf = {name: value for name, value in keyed.items() if name != CSRF}
    for options, status in (({"headers": headers}, 400), ({"headers": without_csrf}, 403)):
        assert client.request("DELETE", "/web/api" + path, json={}, **options).status_code == status
    assert (
        client.request("DELETE", "/web/api/modules/a.b", json={}, headers=keyed).status_code == 405
    )
    assert len(upstream.requests) == count


def test_other_automation_labels_and_bad_keys_are_not_forwarded(upstream):
    client, headers = signed_in(upstream)
    post = {**headers, "Idempotency-Key": "k", "X-Tessera-Automation": "someone-else"}
    assert client.post("/web/api/projects", json={}, headers=post).status_code == 200
    assert "x-tessera-automation" not in upstream.requests[-1].headers
    for key in (None, "", "has space", "x" * 129):
        bad = headers if key is None else {**headers, "Idempotency-Key": key}
        assert client.post("/web/api/projects", json={}, headers=bad).status_code == 400
    plain = client.post(
        "/web/api/projects", content="x", headers={**post, "Content-Type": "text/plain"}
    )
    assert plain.status_code == 415
    assert len(upstream.requests) == 1


def test_request_bodies_are_capped_with_or_without_a_length(upstream):
    client, headers = signed_in(upstream)
    post = {**headers, "Idempotency-Key": "k", "Content-Type": "application/json"}
    body = b"x" * (MAX_REQUEST_BYTES + 1)
    assert client.post("/web/api/projects", content=body, headers=post).status_code == 413
    chunks = iter([body[:1000], body[1000:]])
    assert client.post("/web/api/projects", content=chunks, headers=post).status_code == 413
    assert upstream.requests == []
    assert client.post("/web/api/projects", content=body[:-1], headers=post).status_code == 200


def test_upstream_redirects_and_response_headers_are_not_relayed(upstream):
    client, headers = signed_in(upstream)
    upstream.routes["/recovery"] = httpx.Response(302, headers={"Location": "https://evil.example"})
    response = client.get("/web/api/recovery", headers=headers)
    assert response.status_code == 502 and "location" not in response.headers
    assert len(upstream.requests) == 1
    upstream.routes["/modules"] = httpx.Response(
        200,
        html="<script>1</script>",
        headers={"Set-Cookie": "upstream=1; Path=/", "Server": "x", "X-Other": "1"},
    )
    response = client.get("/web/api/modules", headers=headers)
    assert response.headers["content-type"] == "application/octet-stream"
    for name in ("set-cookie", "server", "x-other"):
        assert name not in response.headers
    client.get("/web/api/me", headers=headers)
    assert "cookie" not in upstream.requests[-1].headers, "no upstream cookie is kept"


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
def test_an_unreachable_control_plane_is_502_and_keeps_the_session(upstream, failure):
    client, headers = signed_in(upstream)
    upstream.routes["/recovery"] = failure("secret-host refused")
    for _ in range(3):
        response = client.get("/web/api/recovery", headers=headers)
        assert response.status_code == 502
        assert response.json() == {"detail": "Control plane is unavailable."}
    del upstream.routes["/recovery"]
    # The same session and CSRF token work again, so the page recovers without a new sign-in.
    response = client.get("/web/api/recovery", headers=headers)
    assert response.status_code == 200 and response.json() == {"ok": True}


def test_response_bodies_are_capped_except_artifact_content(upstream):
    client, headers = signed_in(upstream)
    big = b"x" * (MAX_RESPONSE_BYTES + 1)
    digest = hashlib.sha256(big).hexdigest()
    content = "/artifact-manifests/m1/artifacts/a1/content"
    upstream.routes["/modules"] = httpx.Response(200, content=big)
    upstream.routes[content] = httpx.Response(
        200, content=big, headers={"X-Tessera-Artifact-Sha256": digest}
    )
    refused = client.get("/web/api/modules", headers=headers)
    assert refused.status_code == 502
    # web/bridge-core.mjs matches this text to tell it from an unreachable control plane.
    assert refused.json() == {"detail": "Control response is too large."}
    response = client.get("/web/api" + content, headers=headers)
    assert response.status_code == 200 and response.content == big
    assert response.headers["x-tessera-artifact-sha256"] == digest
    assert response.headers["content-length"] == str(len(big))
    assert MAX_ARTIFACT_BYTES == 64 * 1024 * 1024


SECRET = "PRIVATE-SENTINEL"
MEMORY = "/projects/p1/memory-records"
CONTEXTS = "/projects/p1/agent-contexts"


def test_private_lists_are_relayed_as_counts_and_times_only(upstream):
    client, headers = signed_in(upstream)
    private = {"title": SECRET, "body": SECRET, "author_agent": SECRET, "tags": [SECRET]}
    record = {"project_id": "p1", "updated_at": "2030-01-01T00:00:00Z", "memory_id": SECRET}
    quota = {"active_records": 1, "max_records": 2000, "by_kind": {"fact": {"active_records": 1}}}
    internals = {"active_bytes": 9, "max_bytes": 99, "utilization": 0.1, "note": SECRET}
    kinds = {"fact": {"active_records": 1, "max_records": 500, "note": SECRET}, SECRET: {}}
    upstream.routes[MEMORY] = httpx.Response(
        200,
        json={
            "records": [{**record, **private}, SECRET],
            "next_cursor": SECRET,
            "boundary": SECRET,
            "total": 2,
            "quota_warning": False,
            "quota_warning_kinds": [SECRET],
            "quota": {**quota, **internals, "by_kind": kinds},
        },
    )
    response = client.get(f"/web/api{MEMORY}?pinned=true&limit=1", headers=headers)
    assert upstream.requests[-1].url.query == b"pinned=true&limit=1"
    assert response.json() == {
        "total": 2,
        "quota_warning": False,
        "quota": quota,
        "records": [{"project_id": "p1", "updated_at": "2030-01-01T00:00:00Z"}, None],
    }
    shared = {"project_id": "p1", "created_at": "2030-01-01T00:00:00Z", "classification": "public"}
    file = {"artifact_id": SECRET, "content_base64": SECRET, "destination": SECRET}
    upstream.routes[CONTEXTS] = httpx.Response(
        200, json={"contexts": [{**shared, **private, "id": SECRET}, {**shared, **file}, SECRET]}
    )
    response = client.get(f"/web/api{CONTEXTS}?offset=0&limit=40", headers=headers)
    assert response.json() == {
        "contexts": [{**shared, "artifact": False}, {**shared, "artifact": True}, None]
    }
    # Only the end of the list or a usable offset is relayed; without one the end stays unknown.
    for following, relayed in (
        (None, {"next_offset": None}),
        (40, {"next_offset": 40}),
        *((bad, {}) for bad in (SECRET, [SECRET], {"id": SECRET}, True, False, 0, -1, 1.5)),
    ):
        upstream.routes[CONTEXTS] = httpx.Response(
            200, json={"contexts": [], "next_offset": following}
        )
        response = client.get(f"/web/api{CONTEXTS}?offset=0&limit=40", headers=headers)
        assert response.json() == {"contexts": [], **relayed}


@pytest.mark.parametrize(
    ("quota", "relayed"),
    [
        # Without a usable count the field is left out, so the page reports an unusable answer.
        (None, {}),
        (SECRET, {}),
        ([SECRET], {}),
        ({}, {"quota": {}}),
        ({"active_records": SECRET, "max_records": [SECRET], "by_kind": SECRET}, {"quota": {}}),
        ({"active_records": True, "max_records": -1, "by_kind": None}, {"quota": {}}),
        (
            {
                "active_records": 0,
                "by_kind": {
                    "fact": SECRET,
                    "lesson": {"active_records": SECRET},
                    "working": {"active_records": 0},
                },
            },
            {"quota": {"active_records": 0, "by_kind": {"working": {"active_records": 0}}}},
        ),
    ],
)
def test_memory_quota_is_relayed_as_record_counts_only(upstream, quota, relayed):
    client, headers = signed_in(upstream)
    upstream.routes[MEMORY] = httpx.Response(200, json={"records": [], "total": 0, "quota": quota})
    response = client.get(f"/web/api{MEMORY}?pinned=true&limit=1", headers=headers)
    assert response.json() == {"records": [], "total": 0, **relayed}


def test_every_memory_kind_is_relayed():
    assert set(web_proxy._MEMORY_KINDS) == set(get_args(Kind))


@pytest.mark.parametrize("path", [MEMORY, CONTEXTS])
def test_private_lists_never_relay_an_unreadable_or_refused_body(upstream, path):
    client, headers = signed_in(upstream)
    for body in (SECRET.encode(), b"[" * 100_000, b"\xff", json.dumps([SECRET]).encode()):
        upstream.routes[path] = httpx.Response(200, content=body)
        response = client.get("/web/api" + path, headers=headers)
        assert response.status_code == 200 and response.content == b"{}"
    for status in (403, 404, 408, 409, 503):
        upstream.routes[path] = httpx.Response(status, json={"detail": SECRET})
        response = client.get("/web/api" + path, headers=headers)
        assert response.status_code == status and SECRET not in response.text
    upstream.requests.clear()
    refused = client.get(f"/web/api{path}?query=secret", headers=headers)
    assert refused.status_code == 400
    for method in ("POST", "PUT", "DELETE"):
        write = {**headers, "Idempotency-Key": "k1"}
        assert client.request(method, "/web/api" + path, json={}, headers=write).status_code == 405
    assert upstream.requests == []


@pytest.mark.parametrize(
    "document",
    [
        [],
        {"version": 2, "parameters": {}, "routes": [{"method": "GET", "path": "/me", "query": []}]},
        {"version": 1, "parameters": {}, "routes": []},
        {"version": 1, "parameters": {}, "routes": [{"method": "GET", "path": "/me"}]},
        {"version": 1, "parameters": {}, "routes": [{"method": "GET", "path": "/.*", "query": []}]},
        {"version": 1, "parameters": {}, "routes": [{"method": "*", "path": "/me", "query": []}]},
    ],
)
def test_a_malformed_allowlist_is_refused(document):
    with pytest.raises(ValueError):
        Allowlist(document)


# --- Against the real control API -------------------------------------------------------


def test_end_to_end_with_the_real_control_api(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    token = (state / "owner.header").read_text().split("Bearer ", 1)[1].strip()
    control = create_app(state)
    web = create_web_app(WebConfig(), httpx.ASGITransport(app=control))
    client = TestClient(web, base_url=BASE, follow_redirects=False)

    assert sign_in(client, "W" * 43).status_code == 401
    assert sign_in(client, token).status_code == 200
    headers = {CSRF: client.get("/web/auth/session").json()["csrf"], "Origin": BASE}
    me = client.get("/web/api/me", headers=headers)
    assert me.status_code == 200 and me.json()["kind"] == "local_owner"

    write = {
        **headers,
        "Idempotency-Key": "create-1",
        "X-Tessera-Automation": "desktop-owner",
    }
    created = client.post("/web/api/projects", json={"name": "From a phone"}, headers=write)
    assert created.status_code == 201
    replayed = client.post("/web/api/projects", json={"name": "From a phone"}, headers=write)
    assert replayed.json() == created.json()
    listed = client.get("/web/api/projects?offset=0&limit=10", headers=headers).json()
    assert [project["name"] for project in listed["projects"]] == ["From a phone"]
    assert client.get("/web/api/operator/health", headers=headers).status_code == 200

    # Removal reaches the control plane with its JSON body: nothing is active, so 404.
    module = f"/web/api/projects/{created.json()['id']}/modules/tests.missing"
    write["Idempotency-Key"] = "remove-1"
    removed = client.request("DELETE", module, json={}, headers=write)
    assert (removed.status_code, removed.json()["code"]) == (404, "not_found")

    # Memory reaches the page as counts and a time. Its text stays behind the web server.
    records = f"/projects/{created.json()['id']}/memory-records"
    owner = {"Authorization": f"Bearer {token}", "X-Tessera-Automation": "desktop-owner"}
    direct = TestClient(control, base_url="http://127.0.0.1:8765")
    for index, kind in enumerate(("fact", "working", "fact")):
        body = {"kind": kind, "title": SECRET, "body": SECRET}
        write = {**owner, "Idempotency-Key": f"memory-{index}"}
        assert direct.post(records, json=body, headers=write).status_code in (200, 201)
    newest = direct.get(records, headers=owner).json()["records"][0]
    for query, total, shown in (
        ("pinned=true&limit=1", 0, []),
        ("pinned=false&limit=1", 3, [newest["updated_at"]]),
        ("status=archived&limit=1&offset=9007199254740991", 0, []),
    ):
        response = client.get(f"/web/api{records}?{query}", headers=headers)
        facts = response.json()
        assert response.status_code == 200 and SECRET not in response.text
        assert [record["updated_at"] for record in facts["records"]] == shown
        # The exact object: no sizes, utilization or limits by kind.
        by_kind = {kind: {"active_records": 0} for kind in DEFAULT_KIND_CAPS} | {
            "fact": {"active_records": 2},
            "working": {"active_records": 1},
        }
        assert facts["total"] == total
        assert facts["quota"] == {"active_records": 3, "max_records": 2000, "by_kind": by_kind}
    contexts = f"/web/api/projects/{created.json()['id']}/agent-contexts?offset=0&limit=40"
    assert client.get(contexts, headers=headers).json() == {"contexts": [], "next_offset": None}

    # The control plane itself still refuses every browser: only the proxy drops Origin.
    direct = TestClient(control, base_url="http://127.0.0.1:8765").get(
        "/me", headers={"Authorization": f"Bearer {token}", "Origin": BASE}
    )
    assert direct.status_code == 403


def test_config_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        WebConfig().host = "0.0.0.0"  # type: ignore[misc]

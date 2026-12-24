"""Real server replies that the web and mobile clients are tested against.

This module drives the real control app, and the real web server in front of it, in one process:
no port, no node, no network. It records what they answer and compares that with the checked-in
``web/test/fixtures/control-responses.json``. ``web/test/live-contract.test.mjs`` and
``mobile/test/api/live-contract.test.ts`` replay the same file through the real clients, so a
server change that a client does not expect fails a test.

After an intended server change, write the file again and run both client suites::

    TESSERA_UPDATE_CONTRACT_FIXTURES=1 pytest tests/test_web_mobile_contract_fixtures.py

Values that differ on every run are replaced, and nothing else is changed:

* ``<kind>_<32 hex digits>`` becomes ``<kind>_0001``, ``<kind>_0002``, … in order of appearance.
  The same record keeps the same name everywhere. Bare hex digits become ``id_0001``.
* A UTC timestamp becomes ``2030-01-01T00:00:00.000000Z``.
* The CSRF token becomes ``csrf-0001``.

Only the status, body, ``Content-Type`` and ``Retry-After`` are recorded. Cookies are not.

``requests`` lists every request line that was really sent and got exactly this reply. Both client
suites refuse to replay a reply on any other line, so to use one elsewhere, record it there first.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from tessera_control.api import create_app
from tessera_control.store import DATABASE_NAME, initialize_state
from tessera_control.web_proxy import MAX_RESPONSE_BYTES
from tessera_control.web_server import WebConfig, create_web_app

# Record what the product answers, without the suite's automatic owner label.
pytestmark = pytest.mark.real_owner_trust

FIXTURE = Path(__file__).resolve().parents[1] / "web/test/fixtures/control-responses.json"
UPDATE_ENV = "TESSERA_UPDATE_CONTRACT_FIXTURES"
CONTROL = "http://127.0.0.1:8765"
WEB = "http://127.0.0.1:8780"
CSRF = "X-Tessera-Web-CSRF"
AGENT_TOKEN = "R" * 43
UNKNOWN_TOKEN = "U" * 43
PAGE = "offset=0&limit=100"

RECORD_ID = re.compile(r"\b(?:([a-z]+)_)?[0-9a-f]{32}\b")
TIMESTAMP = re.compile(r"\b\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)")
TOKEN_RUN = re.compile(r"[A-Za-z0-9_-]{43,}")


class Upstream(httpx.AsyncBaseTransport):
    """The web server's way to the control app. A test can cut it or have it answer too much."""

    def __init__(self, app: Any) -> None:
        self.control = httpx.ASGITransport(app=app)
        self.fault: str | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.fault == "down":
            raise httpx.ConnectError("refused", request=request)
        if self.fault == "too_large":
            return httpx.Response(200, content=b" " * (MAX_RESPONSE_BYTES + 1))
        if self.fault == "other_host":
            # As if the control plane had restarted with a --trusted-host list without this name.
            request.headers["Host"] = "other.example.test"
        return await self.control.handle_async_request(request)


@dataclass
class Recorder:
    responses: dict[str, dict[str, Any]] = field(default_factory=dict)
    relayed: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    secrets: set[str] = field(default_factory=set)
    names: dict[str, str] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)

    def alias(self, value: str, kind: str, separator: str) -> str:
        if value not in self.names:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            self.names[value] = f"{kind}{separator}{self.counts[kind]:04}"
        return self.names[value]

    def normalize(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: self.alias(item, "csrf", "-") if key == "csrf" else self.normalize(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.normalize(item) for item in value]
        if not isinstance(value, str):
            return value
        value = RECORD_ID.sub(lambda match: self.alias(match[0], match[1] or "id", "_"), value)
        return TIMESTAMP.sub("2030-01-01T00:00:00.000000Z", value)

    def reply(self, response: httpx.Response) -> dict[str, Any]:
        headers = {
            name: response.headers[name]
            for name in ("content-type", "retry-after")
            if name in response.headers
        }
        is_json = headers.get("content-type") == "application/json"
        body = {"json": self.normalize(response.json())} if is_json else {"text": response.text}
        return {"status": response.status_code, "headers": headers, **body}

    def add(self, name: str, server: str, response: httpx.Response) -> httpx.Response:
        """Record a reply. A name used again is the same reply to one more request line."""
        path = response.request.url.raw_path.decode()
        request = self.normalize(f"{response.request.method} {path}")
        reply = {"server": server, "requests": [], **self.reply(response)}
        known = self.responses.setdefault(name, reply)
        assert {**known, "requests": []} == reply, f"{name} differs for {request}"
        assert request not in known["requests"], f"{name} was already recorded for {request}"
        known["requests"].append(request)
        return response


class Page:
    """One signed-in browser page."""

    def __init__(self, web: Any, token: str) -> None:
        self.client = TestClient(web, base_url=WEB, follow_redirects=False)
        self.signed_in = self.client.post(
            "/web/auth/login", json={"token": token}, headers={"Origin": WEB}
        )
        assert self.signed_in.status_code == 200
        self.session = self.client.get("/web/auth/session")
        self.headers = {CSRF: self.session.json()["csrf"], "Origin": WEB}

    def send(self, method: str, path: str, **options: Any) -> httpx.Response:
        headers = self.headers | options.pop("headers", {})
        return self.client.request(method, f"/web/api{path}", headers=headers, **options)


def record(state_dir: Path) -> Recorder:
    recorder = Recorder()
    _, header = initialize_state(state_dir)
    owner_token = header.read_text(encoding="utf-8").strip().removeprefix("Authorization: Bearer ")
    recorder.secrets |= {owner_token, AGENT_TOKEN, UNKNOWN_TOKEN}
    app = create_app(state_dir)
    control = TestClient(app, base_url=CONTROL)
    upstream = Upstream(app)
    web = create_web_app(WebConfig(), upstream)

    def direct(name: str, method: str, path: str, token: str | None, **options: Any):
        headers = options.pop("headers", {})
        if token is not None:
            headers = {"Authorization": f"Bearer {token}"} | headers
        response = control.request(method, path, headers=headers, **options)
        return recorder.add(name, "control", response)

    def both(name: str, page: Page, token: str, method: str, path: str, **options: Any):
        """The control plane's reply, and the same request relayed by the web server.

        A repeated command carries the same Idempotency-Key, so it is answered, not repeated.
        """
        response = direct(name, method, path, token, **options)
        recorder.relayed.append((name, recorder.reply(page.send(method, path, **options))))
        return response

    def command(key: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"json": body, "headers": {"Idempotency-Key": key}}

    # Signing in, and the session.
    visitor = TestClient(web, base_url=WEB, follow_redirects=False)
    recorder.add("web_signed_out", "web", visitor.get("/web/auth/session"))
    recorder.add("web_signed_out", "web", visitor.get("/web/api/recovery"))
    # What the mobile app gets when it is given this server's address by mistake.
    recorder.add("web_is_not_control", "web", visitor.get("/me"))
    recorder.add("web_is_not_control", "web", visitor.get("/health/live"))
    sign_in = {"json": {"token": UNKNOWN_TOKEN}, "headers": {"Origin": WEB}}
    for attempt in range(6):
        response = visitor.post("/web/auth/login", **sign_in)
        if attempt == 0:
            recorder.add("web_login_refused", "web", response)
    recorder.add("web_login_rate_limited", "web", response)
    web.state.web.limiter = type(web.state.web.limiter)()
    upstream.fault = "down"
    recorder.add("web_login_unavailable", "web", visitor.post("/web/auth/login", **sign_in))
    upstream.fault = None
    page = Page(web, owner_token)
    recorder.secrets.add(page.headers[CSRF])
    recorder.add("web_login", "web", page.signed_in)
    recorder.add("web_session", "web", page.session)

    # Reads, from an empty control plane.
    direct("live", "GET", "/health/live", None)
    both("me", page, owner_token, "GET", "/me")
    both("recovery", page, owner_token, "GET", "/recovery")
    both("projects_empty", page, owner_token, "GET", f"/projects?{PAGE}")

    # Refused requests.
    direct("missing_bearer", "GET", "/me", None)
    direct("bad_bearer", "GET", "/me", UNKNOWN_TOKEN)
    direct("browser_origin", "GET", "/me", owner_token, headers={"Origin": WEB})
    direct("untrusted_host", "GET", "/me", owner_token, headers={"Host": "other.example.test"})
    direct("untrusted_host", "GET", "/health/live", None, headers={"Host": "other.example.test"})
    both("unknown_project", page, owner_token, "GET", f"/projects/project_missing/tasks?{PAGE}")

    # Commands: accepted, repeated key with another body, and a refused body.
    created = both(
        "project_created", page, owner_token, "POST", "/projects", **command("one", {"name": "A"})
    ).json()
    both("conflict", page, owner_token, "POST", "/projects", **command("one", {"name": "B"}))
    both("invalid", page, owner_token, "POST", "/projects", **command("two", {"name": ""}))
    both("projects", page, owner_token, "GET", f"/projects?{PAGE}")
    both("tasks_empty", page, owner_token, "GET", f"/projects/{created['id']}/tasks?{PAGE}")

    # An identity with less access, then the same credential after it was revoked.
    agent = {
        "token": AGENT_TOKEN,
        "kind": "agent",
        "audience": "control",
        "project_id": created["id"],
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    owner = {"Authorization": f"Bearer {owner_token}", "Idempotency-Key": "agent"}
    issued = control.post("/credentials", json=agent, headers=owner)
    assert issued.status_code == 201, issued.text
    agent_page = Page(web, AGENT_TOKEN)
    # The web server ends a session at its first 401, so each relayed 401 needs its own.
    other_agent_page = Page(web, AGENT_TOKEN)
    recorder.secrets |= {agent_page.headers[CSRF], other_agent_page.headers[CSRF]}
    both("forbidden", agent_page, AGENT_TOKEN, "GET", "/operator/health")
    both(
        "forbidden_command",
        agent_page,
        AGENT_TOKEN,
        "POST",
        "/projects",
        **command("three", {"name": "C"}),
    )
    revoked = control.post(
        f"/credentials/{issued.json()['credential_id']}/revoke",
        headers=owner | {"Idempotency-Key": "revoke"},
    )
    assert revoked.status_code == 200, revoked.text
    both("revoked", agent_page, AGENT_TOKEN, "GET", "/recovery")
    both("revoked", other_agent_page, AGENT_TOKEN, "GET", "/me")
    assert agent_page.client.get("/web/auth/session").status_code == 401

    # Refusals and failures of the web server itself. Each is the same for reads and commands.
    connecting = ("GET", "/me", {})
    small_read = ("GET", "/recovery", {})
    listing = ("GET", f"/projects?{PAGE}", {})
    creating = ("POST", "/projects", command("four", {"name": "D"}))
    signed_in_page = page.headers
    page.headers = signed_in_page | {CSRF: "replaced"}
    for method, path, options in (small_read, listing, creating):
        recorder.add("web_stale_csrf", "web", page.send(method, path, **options))
    page.headers = signed_in_page
    recorder.add("web_route_refused", "web", page.send("GET", "/health/live"))
    upstream.fault = "down"
    for method, path, options in (small_read, connecting, listing, creating):
        recorder.add("web_unavailable", "web", page.send(method, path, **options))
    upstream.fault = "too_large"
    for method, path, options in (small_read, creating):
        recorder.add("web_too_large", "web", page.send(method, path, **options))
    upstream.fault = "other_host"
    recorder.add("web_untrusted_host", "web", page.send("GET", "/me"))
    upstream.fault = None

    # A control plane whose database belongs to another version answers nothing else.
    connection = sqlite3.connect(state_dir / DATABASE_NAME)
    with connection:
        connection.execute("UPDATE schema_meta SET schema_version = schema_version + 1")
    connection.close()
    for method, path, options in (small_read, connecting, listing, creating):
        both("not_ready", page, owner_token, method, path, **options)
    recorder.add(
        "web_signed_out_by_choice",
        "web",
        page.client.post("/web/auth/logout", headers=page.headers),
    )
    return recorder


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory) -> Recorder:
    return record(tmp_path_factory.mktemp("contract") / "state")


def rendered(recorder: Recorder) -> str:
    content = {
        "about": "Recorded by tests/test_web_mobile_contract_fixtures.py. Do not edit by hand.",
        "responses": recorder.responses,
    }
    return json.dumps(content, indent=2) + "\n"


def test_the_checked_in_replies_are_what_the_servers_answer(recorded):
    text = rendered(recorded)
    if os.environ.get(UPDATE_ENV) == "1":
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(text, encoding="utf-8")
    assert FIXTURE.is_file(), f"run this test once with {UPDATE_ENV}=1"
    checked_in = json.loads(FIXTURE.read_text(encoding="utf-8"))["responses"]
    # Name by name first: a difference is then easy to read.
    for name, response in recorded.responses.items():
        assert checked_in.get(name) == response, f"{name} changed; see this module's docstring"
    assert FIXTURE.read_text(encoding="utf-8") == text


def test_every_kind_of_reply_is_recorded(recorded):
    statuses = {name: reply["status"] for name, reply in recorded.responses.items()}
    assert statuses == {
        "web_signed_out": 401,
        "web_is_not_control": 404,
        "web_login_refused": 401,
        "web_login_rate_limited": 429,
        "web_login_unavailable": 502,
        "web_login": 200,
        "web_session": 200,
        "live": 200,
        "me": 200,
        "recovery": 200,
        "projects_empty": 200,
        "missing_bearer": 401,
        "bad_bearer": 401,
        "browser_origin": 403,
        "untrusted_host": 400,
        "unknown_project": 404,
        "project_created": 201,
        "conflict": 409,
        "invalid": 422,
        "projects": 200,
        "tasks_empty": 200,
        "forbidden": 403,
        "forbidden_command": 403,
        "revoked": 401,
        "web_stale_csrf": 403,
        "web_route_refused": 404,
        "web_unavailable": 502,
        "web_too_large": 502,
        "web_untrusted_host": 400,
        "not_ready": 503,
        "web_signed_out_by_choice": 200,
    }


def test_the_web_server_relays_control_replies_unchanged(recorded):
    """So the web client can be tested against the control plane's own replies."""
    assert len({name for name, _ in recorded.relayed}) >= 10
    for name, relayed in recorded.relayed:
        response = recorded.responses[name]
        assert relayed == {key: response[key] for key in relayed}, name


def test_the_recording_holds_no_credential(recorded):
    for text in (rendered(recorded), FIXTURE.read_text(encoding="utf-8")):
        assert TOKEN_RUN.search(text) is None
        assert not any(secret in text for secret in recorded.secrets)

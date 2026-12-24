"""Failures at the REST and MCP boundary keep one readable shape (never a bare 500 or a raw
Python exception text)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from tessera_control.api import create_app
from tessera_control.cli import main
from tessera_control.json_text_guard import RefuseSurrogateTextMiddleware
from tessera_control.store import initialize_state

INVALID = {"detail": "Invalid request.", "code": "invalid_request"}
UNAUTHORIZED = {"detail": "Unauthorized", "code": "unauthorized"}


@pytest.fixture
def world(tmp_path):
    state = tmp_path / "state"
    _, header = initialize_state(state)
    app = create_app(state)
    name, value = Path(header).read_text().strip().split(": ", 1)
    client = TestClient(app, raise_server_exceptions=False, headers={name: value})
    project = client.post("/projects", json={"name": "p"}, headers={"Idempotency-Key": "p"})
    return app, client, project.json()["id"]


CURSORS = [
    ("agent-contexts", "offset"),
    ("agent-proposals", "offset"),
    ("agent-workflow-proposals", "offset"),
    ("agent-authority-requests", "offset"),
    ("agent-loop/pauses", "offset"),
    ("review-jobs", "offset"),
    ("review-findings", "offset"),
    ("agents/a/log", "after"),
]


@pytest.mark.parametrize("path,name", CURSORS)
def test_a_cursor_sqlite_cannot_hold_is_a_validation_error(world, path, name):
    _, client, project = world
    reply = client.get(f"/projects/{project}/{path}", params={name: 2**63})
    assert reply.status_code == 422 and reply.json()["detail"] == "Invalid request."


def test_text_that_is_not_unicode_is_a_validation_error(world):
    _, client, _ = world
    body = {"thread_id": "t", "intent": "direction", "body": "\ud800"}
    reply = client.post(
        "/interaction/messages",
        content=json.dumps(body).encode(),
        headers={"Idempotency-Key": "s", "Content-Type": "application/json"},
    )
    assert reply.status_code == 422 and reply.json() == INVALID


def _decide(client, project, scope, key):
    body = {
        "project_id": project,
        "kind": "direction",
        "scope": scope,
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    return client.post(
        "/interaction/decisions",
        content=json.dumps(body).encode(),  # a surrogate is sent as its escape
        headers={"Idempotency-Key": key, "Content-Type": "application/json"},
    )


@pytest.mark.parametrize("scope", [{"a": "\ud800"}, {"\udfff": 1}, {"a": [{"b": "x\udc00y"}]}])
def test_a_decision_with_a_lone_surrogate_stores_nothing(world, scope):
    app, client, project = world
    reply = _decide(client, project, scope, "d")
    assert reply.status_code == 422 and reply.json() == INVALID
    path = f"/interaction/projects/{project}/decisions"
    listed = client.get(path)
    assert listed.status_code == 200 and listed.json() == {"decisions": []}
    with closing(sqlite3.connect(app.state.store.database_path)) as db:
        assert db.execute("SELECT count(*) FROM decision_requests").fetchone() == (0,)
        kept = db.execute("SELECT count(*) FROM idempotency WHERE path='/interaction/decisions'")
        assert kept.fetchone() == (0,)
    # The key was not used up, and an escaped surrogate pair is ordinary text.
    made = _decide(client, project, {"a": "\U0001f600"}, "d")
    assert made.status_code == 201 and made.json()["scope"] == {"a": "\U0001f600"}
    assert [row["id"] for row in client.get(path).json()["decisions"]] == [made.json()["id"]]


def _through_guard(messages, content_type=b"application/json"):
    """What the app behind the guard received (None: never called) and what was sent."""
    received, sent, waiting = None, [], iter(messages)

    async def app(scope, receive, send):
        nonlocal received
        received = [await receive() for _ in messages]

    async def receive():
        return next(waiting)

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
    if content_type is not None:
        scope["headers"] = [(b"content-type", content_type)]
    asyncio.run(RefuseSurrogateTextMiddleware(app)(scope, receive, send))
    return received, sent


def _part(body, more=False):
    return {"type": "http.request", "body": body, "more_body": more}


GONE = {"type": "http.disconnect"}


@pytest.mark.parametrize(
    "messages,content_type",
    [
        ([_part(b'{"a":', True), _part(b'"x"}'), GONE], b"application/json"),
        ([_part(b'{"a":"\\ud8', True), GONE], b"application/json"),
        ([_part(b""), GONE], b"application/json"),
        ([_part(b'{"a":"\\ud800"'), GONE], b"application/json"),  # not valid JSON
        ([_part(b'{"a":"\\\\ud800"}'), GONE], b"application/json"),  # an escaped backslash
        ([_part(b'"\\ud800"'), GONE], b"text/plain"),
        ([_part(b'"\\ud800"'), GONE], None),
    ],
)
def test_the_surrogate_guard_replays_what_it_admits_unchanged(messages, content_type):
    assert _through_guard(messages, content_type) == (messages, [])


@pytest.mark.parametrize(
    "messages,content_type",
    [
        ([_part(b'{"a":"\\ud8', True), _part(b'00"}')], b"application/json"),  # split escape
        ([_part(b'"\\uDFFF"')], b"application/merge-patch+json; charset=utf-8"),
        ([_part(b'"\xed\xa0\x80"')], b"application/json"),  # unescaped
        ([_part('"\\ud800"'.encode("utf-16"))], b"application/json"),
    ],
)
def test_the_surrogate_guard_refuses_before_the_app(messages, content_type):
    received, sent = _through_guard(messages, content_type)
    assert received is None and sent[0]["status"] == 422
    assert json.loads(sent[1]["body"]) == INVALID


def _not_encodable(_text):
    return UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")


def _raising(code=None, kind=RuntimeError, text="secret-detail"):
    def fail(*_args, **_kwargs):
        error = kind(text)
        if code is not None:
            error.sqlite_errorcode = code
        raise error

    return fail


@pytest.mark.parametrize(
    "fail,status,code",
    [
        (_raising(), 500, "internal_error"),
        (_raising(kind=OverflowError), 500, "internal_error"),
        (_raising(kind=_not_encodable), 500, "internal_error"),  # only stored data can cause it
        (_raising(sqlite3.SQLITE_ERROR, sqlite3.OperationalError), 500, "internal_error"),
        (_raising(sqlite3.SQLITE_BUSY, sqlite3.OperationalError), 503, "store_busy"),
        (_raising(sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.OperationalError), 503, "store_busy"),
        (
            _raising(None, OverflowError, "Python int too large to convert to SQLite INTEGER"),
            422,
            INVALID["code"],
        ),
    ],
)
def test_an_unhandled_failure_is_json_without_its_text(world, monkeypatch, fail, status, code):
    app, client, _ = world
    monkeypatch.setattr(app.state.store, "me", fail)
    reply = client.get("/me")
    assert reply.status_code == status and reply.json()["code"] == code
    assert set(reply.json()) == {"detail", "code"} and "secret-detail" not in reply.text
    assert (reply.headers.get("retry-after") == "1") is (status == 503)


def test_an_unauthenticated_call_names_the_scheme(world):
    _, client, _ = world
    reply = client.get("/me", headers={"Authorization": "Basic x"})
    assert reply.status_code == 401 and reply.json() == UNAUTHORIZED
    assert reply.headers["www-authenticate"] == "Bearer"


def test_a_recorded_refusal_carries_detail_beside_reason(world):
    _, client, _ = world
    reply = client.post(
        "/admin/campaign-providers",
        json={"action": "add", "section": "self-hosted", "entry": {}},
        headers={"Idempotency-Key": "r"},
    )
    assert reply.status_code == 409 and reply.json()["status"] == "refused"
    assert reply.json()["detail"] == reply.json()["reason"]


def test_the_manifest_command_refuses_an_unusable_path_in_one_line(tmp_path, capsys):
    for extra in (
        ["--out", str(tmp_path / "absent" / "m.json")],
        ["--out", str(tmp_path)],
        ["--out", str(tmp_path / "m.json"), "--state-dir", str(tmp_path / "absent")],
    ):
        assert main(["mcp", "manifest", *extra]) == 2
        shown = capsys.readouterr().err
        assert shown.startswith("Cannot write the tool manifest: ") and shown.count("\n") == 1
    assert list(tmp_path.iterdir()) == []


# -- MCP -------------------------------------------------------------------------------------


def _mcp(tmp_path, reply, *, token=b"synthetic-agent-token", ca=None, **flags):
    pytest.importorskip("mcp")
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.server import create_server

    reference = tmp_path / "token"
    reference.write_bytes(token)
    reference.chmod(0o600)
    config = Config("http://127.0.0.1:8765", reference, "proj1", "dest", ca)
    return create_server(ControlClient(config, httpx.MockTransport(reply)), **flags)


def _error(server, tool, arguments):
    from mcp.server.fastmcp.exceptions import ToolError

    with pytest.raises(ToolError) as caught:
        asyncio.run(server.call_tool(tool, arguments))
    return caught.value


@pytest.mark.parametrize(
    "status,advice",
    [
        (401, "must be renewed"),
        (403, "Do not retry"),
        (404, "check the id"),
        (409, "read the record again"),
        (422, "input schema"),
        (503, "can be retried later"),
    ],
)
def test_a_denied_tool_call_says_what_to_do(tmp_path, status, advice):
    from tessera_mcp.client import ControlError

    server = _mcp(tmp_path, lambda r: httpx.Response(status, json={"detail": "secret-detail"}))
    error = _error(server, "tessera_status", {})
    assert f"(HTTP {status})" in str(error) and advice in str(error)
    assert "secret-detail" not in str(error)
    assert isinstance(error.__cause__, ControlError)


@pytest.mark.parametrize("answer", [b"[]", b"null", b'"x"'])
def test_an_answer_that_is_not_an_object_is_never_a_success(tmp_path, answer):
    server = _mcp(tmp_path, lambda r: httpx.Response(200, content=answer), campaign_tools=True)
    assert "invalid response" in str(_error(server, "tessera_status", {}))
    cancel = {
        "campaign_id": "c",
        "expected_revision": 1,
        "reason": "r",
        "idempotency_key": "my-key",
    }
    # The write may have been applied, so its key is named for an exact replay.
    text = str(_error(server, "tessera_cancel_campaign", cancel))
    assert "Outcome unknown" in text and "my-key" in text


def test_an_unexpected_answer_is_not_a_bare_key_error(tmp_path):
    server = _mcp(tmp_path, lambda r: httpx.Response(200, json={}))
    text = str(_error(server, "tessera_list_contexts", {}))
    assert "unexpected answer" in text and "KeyError" in text and "'contexts'" not in text


def test_an_unusable_reference_is_named_without_its_content(tmp_path):
    def unsent(request):
        pytest.fail("nothing may be sent")

    server = _mcp(tmp_path, unsent, token=b"\xff\xfe")
    assert str(_error(server, "tessera_status", {})).endswith("Invalid agent credential reference")
    server = _mcp(tmp_path, unsent, ca=tmp_path / "absent.pem")
    text = str(_error(server, "tessera_status", {}))
    assert "CA bundle" in text and str(tmp_path) not in text


@pytest.mark.parametrize("tool", ["tessera_attempt_score_compute", "tessera_attempt_score_propose"])
def test_a_planned_diagnostic_can_be_scored_over_mcp(tmp_path, tool):
    sent = []
    server = _mcp(
        tmp_path,
        lambda r: sent.append(json.loads(r.content)) or httpx.Response(200, json={}),
        experiment_actions=frozenset({"experiments:read", "experiments:propose"}),
    )
    given = {"program_id": "p", "periods": [], "role": "diagnostic", "campaign_id": "c"}
    given |= {"label": "zero_cost", "series": "absolute"}
    key = {"idempotency_key": "k"} if tool.endswith("propose") else {}
    asyncio.run(server.call_tool(tool, given | key))
    assert sent[0]["label"] == "zero_cost" and sent[0]["series"] == "absolute"


def test_experiment_runs_can_be_paged_over_mcp(tmp_path):
    sent = []
    server = _mcp(
        tmp_path,
        lambda r: sent.append(dict(r.url.params)) or httpx.Response(200, json={}),
        experiment_actions=frozenset({"experiments:read"}),
    )
    asyncio.run(server.call_tool("tessera_experiments_list", {"offset": 100, "limit": 50}))
    assert sent[0]["offset"] == "100" and sent[0]["limit"] == "50"
    text = str(_error(server, "tessera_experiments_list", {"limit": 201}))
    assert "Pagination" in text and len(sent) == 1

"""Owner-only person enrolment tools: secret handling and thin pass-through."""

from __future__ import annotations

import asyncio
import json
import os
import stat

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from tessera_mcp.client import ControlClient
from tessera_mcp.config import Config
from tessera_mcp.server import create_server

TOOLS = {"tessera_enroll_person", "tessera_list_people", "tessera_renew_person"}
STORED = {
    "principal_id": "p1",
    "credential_id": "c1",
    "label": "Reviewer",
    "role": "researcher",
    "kind": "person",
    "expires_at": "2030-01-01T00:00:00Z",
    "enrolled_by_principal_id": "owner1",
}


def _server(tmp_path, handler, *, flag=True):
    reference = tmp_path / "owner.token"
    reference.write_text("synthetic-owner-token")
    reference.chmod(0o600)
    client = ControlClient(
        Config("http://127.0.0.1:8765", reference, "proj1", "dest"), httpx.MockTransport(handler)
    )
    return create_server(client, person_enrollment_tool=flag)


def _call(server, name, arguments):
    result = asyncio.run(server.call_tool(name, arguments))
    return result[1] if isinstance(result, tuple) else result


def _names(server):
    return {t.name for t in asyncio.run(server.list_tools())}


def _dir(tmp_path):
    out = tmp_path / "creds"
    out.mkdir(mode=0o700)
    return out


def test_registered_only_with_the_flag(tmp_path):
    handler = lambda request: httpx.Response(200, json={})  # noqa: E731
    assert not TOOLS & _names(_server(tmp_path, handler, flag=False))
    assert TOOLS <= _names(_server(tmp_path, handler))


def test_flag_alone_registers_only_these_tools(tmp_path, monkeypatch):
    from tessera_mcp import server as module

    reference = tmp_path / "cli.token"
    reference.write_text("synthetic-token")
    reference.chmod(0o600)
    for name, value in {
        "TESSERA_CONTROL_URL": "http://127.0.0.1:8765",
        "TESSERA_AGENT_TOKEN_FILE": str(reference),
        "TESSERA_PROJECT_ID": "proj1",
        "TESSERA_AGENT_DESTINATION": "dest",
    }.items():
        monkeypatch.setenv(name, value)
    built: list = []

    class Stub:
        def run(self, transport):
            return None

    monkeypatch.setattr(module, "create_server", lambda c, **k: built.append(k) or Stub())
    monkeypatch.setattr(module, "_live_actions", lambda client: pytest.fail("no live scope read"))
    assert module.main(["--person-enrollment-tool"]) == 0
    assert built == [{"campaign_tools": False, "person_enrollment_tool": True}]
    handler = lambda request: httpx.Response(200, json={})  # noqa: E731
    reference2 = tmp_path / "t2"
    reference2.write_text("x")
    reference2.chmod(0o600)
    client = ControlClient(
        Config("http://127.0.0.1:8765", reference2, "p", "d"), httpx.MockTransport(handler)
    )
    solo = create_server(client, person_enrollment_tool=True)
    assert TOOLS <= _names(solo)
    assert not {n for n in _names(solo) if "campaign" in n or "approve" in n}


def test_enroll_writes_a_private_header_file_and_never_returns_the_token(tmp_path):
    seen: list = []

    def handler(request):
        seen.append((request.method, request.url.path, request.headers["idempotency-key"]))
        seen.append(json.loads(request.content))
        return httpx.Response(201, json=STORED)

    path = _dir(tmp_path) / "person.header"
    server = _server(tmp_path, handler)
    result = _call(
        server,
        "tessera_enroll_person",
        {
            "label": "Reviewer",
            "valid_hours": 24,
            "credential_path": str(path),
            "idempotency_key": "k1",
        },
    )
    method, url, key = seen[0]
    body = seen[1]
    assert (method, url, key) == ("POST", "/people", "k1")
    assert set(body) == {"token", "label", "expires_at"} and body["label"] == "Reviewer"
    assert len(body["token"]) >= 43 and body["expires_at"].endswith("Z")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert path.read_text() == f"Authorization: Bearer {body['token']}\n"
    assert body["token"] not in json.dumps(result)
    assert result["credential_written"] is True and result["credential_path"] == str(path)
    assert result["principal_id"] == "p1" and result["credential_id"] == "c1"
    # replay with the same key: stored ids, no token, no second file write, no second call
    again = _call(
        server,
        "tessera_enroll_person",
        {
            "label": "Reviewer",
            "valid_hours": 24,
            "credential_path": str(path),
            "idempotency_key": "k1",
        },
    )
    assert again["credential_written"] is False and again["principal_id"] == "p1"
    assert len(seen) == 2


def test_it_refuses_to_overwrite_and_sends_nothing(tmp_path):
    calls: list = []

    def handler(request):
        calls.append(1)
        return httpx.Response(201, json=STORED)

    path = _dir(tmp_path) / "person.header"
    path.write_text("keep")
    with pytest.raises(ToolError, match="refusing to overwrite"):
        _call(
            _server(tmp_path, handler),
            "tessera_enroll_person",
            {"label": "A", "credential_path": str(path)},
        )
    assert path.read_text() == "keep" and not calls


def test_it_refuses_a_missing_or_writable_directory(tmp_path):
    handler = lambda request: pytest.fail("must not call control")  # noqa: E731
    server = _server(tmp_path, handler)
    with pytest.raises(ToolError, match="already exist"):
        _call(
            server,
            "tessera_enroll_person",
            {"label": "A", "credential_path": str(tmp_path / "no" / "f")},
        )
    loose = tmp_path / "loose"
    loose.mkdir()
    loose.chmod(0o777)
    with pytest.raises(ToolError, match="writable"):
        _call(server, "tessera_enroll_person", {"label": "A", "credential_path": str(loose / "f")})


def test_it_writes_nothing_on_a_control_error_and_403_is_passed_through(tmp_path):
    path = _dir(tmp_path) / "person.header"
    server = _server(tmp_path, lambda request: httpx.Response(403, json={"detail": "secret"}))
    with pytest.raises(ToolError) as caught:
        _call(server, "tessera_enroll_person", {"label": "A", "credential_path": str(path)})
    assert "HTTP 403" in str(caught.value) and "secret" not in str(caught.value)
    assert not path.exists()


def test_a_write_failure_sends_nothing_and_leaks_no_token(tmp_path, monkeypatch):
    from tessera_mcp import people_tools

    tokens: list = []

    def broken(path, token):
        tokens.append(token)
        raise OSError("disk full " + token)

    monkeypatch.setattr(people_tools, "_write_header", broken)
    path = _dir(tmp_path) / "person.header"
    with pytest.raises(ToolError, match="nothing was sent") as caught:
        _call(
            _server(tmp_path, lambda request: pytest.fail("must not call control")),
            "tessera_enroll_person",
            {"label": "A", "credential_path": str(path)},
        )
    assert tokens and tokens[0] not in str(caught.value)


class _LossyControl:
    """Commits each new key once, like control, but loses the first answers."""

    def __init__(self, lose=1, failure=None):
        self.lose, self.failure = lose, failure
        self.bodies: list[bytes] = []
        self.keys: list[str] = []
        self.people: dict[str, bytes] = {}

    def __call__(self, request):
        self.bodies.append(request.content)
        self.keys.append(request.headers["idempotency-key"])
        if self.people.setdefault(self.keys[-1], request.content) != request.content:
            return httpx.Response(409, json={"detail": "key reused"})
        if self.lose:
            self.lose -= 1
            if self.failure is None:
                raise httpx.ReadTimeout("lost", request=request)
            return self.failure
        return httpx.Response(201, json=STORED)


@pytest.mark.parametrize(
    "failure",
    [
        None,
        httpx.Response(503, json={"detail": "secret-body"}),
        httpx.Response(201, content=b"not json secret-body"),
        httpx.Response(201, json=["secret-body"]),
    ],
)
def test_a_lost_answer_keeps_the_file_and_an_exact_replay_finishes(tmp_path, failure):
    control = _LossyControl(failure=failure)
    server = _server(tmp_path, control)
    path = _dir(tmp_path) / "person.header"
    arguments = {"label": "A", "credential_path": str(path), "valid_hours": 24}
    with pytest.raises(ToolError, match="Outcome unknown") as caught:
        _call(server, "tessera_enroll_person", arguments)
    text, key = str(caught.value), control.keys[0]
    token = json.loads(control.bodies[0])["token"]
    assert key in text and str(path) in text  # what the replay needs, though no key was given
    assert "revoke" in text and "renewal cannot recover" in text
    assert token not in text and "secret-body" not in text and "synthetic-owner" not in text
    assert path.read_text() == f"Authorization: Bearer {token}\n"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    result = _call(server, "tessera_enroll_person", {**arguments, "idempotency_key": key})
    assert result["credential_written"] is True and token not in json.dumps(result)
    assert control.bodies[0] == control.bodies[1]  # same token and original expires_at
    assert len(control.people) == 1
    assert path.read_text() == f"Authorization: Bearer {token}\n"


def test_the_file_exists_before_control_is_called(tmp_path):
    path = _dir(tmp_path) / "person.header"

    def handler(request):
        token = json.loads(request.content)["token"]
        assert path.read_text() == f"Authorization: Bearer {token}\n"
        return httpx.Response(201, json=STORED)

    _call(
        _server(tmp_path, handler),
        "tessera_enroll_person",
        {"label": "A", "credential_path": str(path)},
    )


def test_a_refused_connection_leaves_no_file_and_says_not_sent(tmp_path):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    path = _dir(tmp_path) / "person.header"
    with pytest.raises(ToolError, match="not sent"):
        _call(
            _server(tmp_path, refuse),
            "tessera_enroll_person",
            {"label": "A", "credential_path": str(path)},
        )
    assert not path.exists()


@pytest.mark.parametrize("completed", [False, True])
def test_a_reused_key_with_other_arguments_is_refused(tmp_path, completed):
    control = _LossyControl(lose=0 if completed else 1)
    server = _server(tmp_path, control)
    directory = _dir(tmp_path)
    arguments = {
        "label": "A",
        "credential_path": str(directory / "a"),
        "valid_hours": 24,
        "idempotency_key": "k1",
    }
    if completed:
        _call(server, "tessera_enroll_person", arguments)
    else:
        with pytest.raises(ToolError, match="Outcome unknown"):
            _call(server, "tessera_enroll_person", arguments)
    for change in (
        {"label": "B"},
        {"valid_hours": 25},
        {"credential_path": str(directory / "b")},
    ):
        with pytest.raises(ToolError, match="different label, credential_path or valid_hours"):
            _call(server, "tessera_enroll_person", {**arguments, **change})
    assert len(control.bodies) == 1 and not (directory / "b").exists()


def test_a_refused_replay_never_deletes_the_only_token(tmp_path):
    """A 4xx on the replay says nothing about the first attempt, which may have committed."""
    answers = iter([None, httpx.Response(401, json={})])

    def handler(request):
        answer = next(answers)
        if answer is None:
            raise httpx.ReadTimeout("lost", request=request)
        return answer

    server = _server(tmp_path, handler)
    path = _dir(tmp_path) / "person.header"
    arguments = {"label": "A", "credential_path": str(path), "idempotency_key": "k1"}
    with pytest.raises(ToolError, match="Outcome unknown"):
        _call(server, "tessera_enroll_person", arguments)
    before = path.read_bytes()
    with pytest.raises(ToolError, match="HTTP 401.*file was kept"):
        _call(server, "tessera_enroll_person", arguments)
    assert path.read_bytes() == before


def test_a_replay_refuses_a_changed_credential_file(tmp_path):
    control = _LossyControl()
    server = _server(tmp_path, control)
    path = _dir(tmp_path) / "person.header"
    arguments = {"label": "A", "credential_path": str(path), "idempotency_key": "k1"}
    with pytest.raises(ToolError, match="Outcome unknown"):
        _call(server, "tessera_enroll_person", arguments)
    path.write_text("Authorization: Bearer something-else\n")
    with pytest.raises(ToolError, match="missing or changed") as caught:
        _call(server, "tessera_enroll_person", arguments)
    assert "something-else" not in str(caught.value) and len(control.bodies) == 1


def test_a_lost_renewal_replays_the_same_expiry(tmp_path, monkeypatch):
    from tessera_mcp import people_tools

    moments = iter(["2030-01-01T00:00:00Z", "2030-01-01T00:00:09Z", "2030-01-01T00:00:10Z"])
    monkeypatch.setattr(people_tools, "_expiry", lambda hours: next(moments))
    control = _LossyControl()
    server = _server(tmp_path, control)
    with pytest.raises(ToolError, match="Outcome unknown") as caught:
        _call(server, "tessera_renew_person", {"principal_id": "p1"})
    key = control.keys[0]
    assert key in str(caught.value)
    replay = {"principal_id": "p1", "idempotency_key": key}
    with pytest.raises(ToolError, match="different principal_id"):
        _call(server, "tessera_renew_person", {**replay, "principal_id": "p2"})
    _call(server, "tessera_renew_person", replay)
    assert control.bodies[0] == control.bodies[1] and len(control.people) == 1


def test_list_and_renew_paths_and_bodies(tmp_path):
    seen: list = []

    def handler(request):
        seen.append(
            (
                request.method,
                request.url.raw_path.decode(),
                request.headers.get("idempotency-key"),
                json.loads(request.content) if request.content else None,
            )
        )
        return httpx.Response(200, json={"ok": True})

    server = _server(tmp_path, handler)
    _call(server, "tessera_list_people", {"offset": 5, "limit": 10})
    _call(
        server,
        "tessera_renew_person",
        {"principal_id": "p 1", "valid_hours": 48, "idempotency_key": "r1"},
    )
    assert seen[0] == ("GET", "/people?offset=5&limit=10", None, None)
    method, url, key, body = seen[1]
    assert (method, url, key) == ("POST", "/people/p%201/renew", "r1")
    assert list(body) == ["expires_at"] and body["expires_at"].endswith("Z")
    with pytest.raises(ToolError, match="Invalid record identifier"):
        _call(server, "tessera_renew_person", {"principal_id": "p/1"})
    assert len(seen) == 2
    with pytest.raises(ToolError):
        _call(server, "tessera_renew_person", {"principal_id": "p1", "valid_hours": 169})
    with pytest.raises(ToolError):
        _call(server, "tessera_list_people", {"limit": 0})

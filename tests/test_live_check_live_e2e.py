"""``tessera api check`` and ``tessera mcp check`` against the real thing on loopback: the real
control app under uvicorn, credentials issued by the real store, and a real
``python -m tessera_mcp.server`` child. Synthetic data only; nothing leaves the machine."""

from __future__ import annotations

import functools
import json
import os
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from campaign_fixture import Env
from mcp_required import require_mcp

from tessera_control import live_check_api
from tessera_control.api import create_app
from tessera_control.cli import main

SRC = Path(__file__).resolve().parents[1] / "src"
# The real schema, generated once: it is the slow part of a check and the same each time.
OPENAPI = functools.cache(live_check_api.generate_openapi)
DESTINATION = "planner.local"  # the one campaign_fixture.Env enrols its agents for


def _token(name):
    return f"synthetic-{name}-token-" + "x" * 30  # as campaign_fixture.Env issues them


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    root = tmp_path_factory.mktemp("live")
    env = Env(root)
    env.human()
    env.agent(["campaign:read"], "agent")
    app, requests = create_app(env.state), []

    async def recording(scope, receive, send):
        if scope["type"] == "http":
            names = {name for name, _ in scope["headers"]}
            requests.append((scope["method"], scope["path"], b"authorization" in names))
        await app(scope, receive, send)

    files = {}
    for name, token in (
        ("human", _token("human")),
        ("agent", _token("agent")),
        ("wrong", _token("never-issued")),
    ):
        files[name] = root / f"{name}.credential"
        files[name].write_text(token + "\n")
        files[name].chmod(0o600)

    listener = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(recording, log_level="critical", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "the server did not start"
            time.sleep(0.01)
        yield SimpleNamespace(
            env=env,
            files=files,
            requests=requests,
            url=f"http://127.0.0.1:{listener.getsockname()[1]}",
        )
    finally:
        server.should_exit = True
        thread.join(20)
        listener.close()
        assert not thread.is_alive()


def _contents(env):
    """Every row of every table, so any write at all shows."""
    names = [
        row["name"]
        for row in env.query("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    ]
    return {name: [tuple(row) for row in env.query(f'SELECT * FROM "{name}"')] for name in names}


@pytest.fixture
def check(world, monkeypatch, capfd):
    """Run the command line; afterwards nothing was written, sent but GET, or printed."""
    for name in [name for name in os.environ if name.startswith("TESSERA_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("PYTHONPATH", str(SRC))  # for the MCP server child
    monkeypatch.setattr(live_check_api, "generate_openapi", OPENAPI)
    world.requests.clear()
    before = _contents(world.env)

    def run(*argv, url=world.url, who=None, text=False):
        if who is not None:
            argv += ("--token-file", world.files[who])
        if who == "agent":
            argv += ("--destination", DESTINATION, "--project-id", world.env.project["id"])
        code = main([*map(str, argv), "--control-url", url, *([] if text else ["--json"])])
        out, err = capfd.readouterr()  # file descriptors: a child's output counts too
        assert "synthetic-" not in out + err and "Traceback" not in out + err
        if text:
            return SimpleNamespace(code=code, out=out)
        document = json.loads(out)
        assert document["ok"] is (code == 0)
        return SimpleNamespace(
            code=code,
            status={c["id"]: c["status"] for c in document["checks"]},
            message={c["id"]: c["message"] for c in document["checks"]},
        )

    yield run
    assert {method for method, _, _ in world.requests} <= {"GET"}
    assert _contents(world.env) == before


def _only(result, **expected):
    """The checks that did not pass, by id with ``_`` for ``.``."""
    return {k.replace(".", "_"): v for k, v in result.status.items() if v != "PASS"} == expected


def test_api_without_a_credential(world, check):
    result = check("api", "check")
    assert result.code == 0 and _only(result, auth_credential="WARN"), result
    assert "generated in process" in result.message["api.openapi"]
    paths = [path for _, path, _ in world.requests]
    assert paths == ["/health/live", "/health", "/health/ready", "/openapi.json", "/me", "/me"]
    assert [sent for _, _, sent in world.requests] == [False] * 5 + [True]  # the invalid one


def test_api_with_a_persons_credential(check):
    result = check("api", "check", who="human")
    assert result.code == 0 and _only(result), result
    assert "GET /me: HTTP 200" in result.message["auth.credential"]


def test_api_with_an_enrolled_agents_credential(check):
    result = check("api", "check", who="agent")
    assert result.code == 0 and _only(result), result
    message = result.message["auth.credential"]
    assert "GET /external-agent/status: HTTP 200" in message and "campaign:read" in message


def test_api_text_output(check):
    result = check("api", "check", who="human", text=True)
    assert result.code == 0 and "Result: ok (8 passed, 0 warnings, 0 failed)" in result.out


def test_api_with_an_unknown_credential(check):
    result = check("api", "check", who="wrong")
    assert result.code == 1 and _only(result, auth_credential="FAIL"), result
    assert "HTTP 401" in result.message["auth.credential"]


def test_api_when_control_is_not_running(world, check):
    with socket.socket() as held:  # bound but not listening
        held.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{held.getsockname()[1]}"
        result = check("api", "check", url=url, who="human")
    assert result.code == 1 and result.status["api.live"] == "FAIL"
    assert result.status["auth.credential"] == "WARN"
    assert world.requests == []


# -- MCP -------------------------------------------------------------------------------------


@pytest.fixture
def mcp_extra():
    require_mcp()


def test_mcp_live_handshake(world, check, mcp_extra):
    result = check("mcp", "check", who="agent")
    # A credential with one scope is offered part of the manifest.
    assert result.code == 0 and _only(result, mcp_live_optional="WARN"), result
    assert "registered tools equal the manifest" in result.message["mcp.registry"]
    assert int(result.message["mcp.live.tools"].split()[0]) >= 1
    # The child itself read its scopes, with the credential.
    assert ("GET", "/external-agent/status", True) in world.requests


def test_api_and_mcp_together(check, mcp_extra):
    result = check("api", "check", "--mcp", who="agent")
    assert result.code == 0 and _only(result, mcp_live_optional="WARN"), result
    assert {"api.live", "auth.credential", "mcp.registry", "mcp.live.tools"} <= set(result.status)


def test_mcp_with_an_unknown_credential(world, check, mcp_extra):
    result = check(
        *("mcp", "check", "--destination", DESTINATION),
        *("--project-id", world.env.project["id"]),
        who="wrong",
    )
    assert result.code == 1 and result.status["mcp.live.scopes"] == "FAIL", result


def test_mcp_without_a_credential_starts_no_server(world, check, mcp_extra):
    result = check("mcp", "check")
    assert result.code == 0 and _only(result, mcp_live="WARN"), result
    assert world.requests == []


@pytest.mark.parametrize("argv", [("api", "check"), ("api", "check", "--mcp"), ("mcp", "check")])
def test_offline_sends_nothing(world, check, argv, request):
    if "mcp" in " ".join(argv):
        request.getfixturevalue("mcp_extra")
    result = check(*argv, "--offline", who="agent")
    assert result.code == 0 and "PASS" in result.status.values(), result
    assert set(result.status) - {"api.live", "mcp.live"} == {
        *(["api.openapi"] if argv[0] == "api" else []),
        *(["mcp.manifest", "mcp.registry"] if "mcp" in " ".join(argv) else []),
    }
    assert world.requests == []

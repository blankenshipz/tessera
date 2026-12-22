"""Peer failure paths: malformed input, outages, contention, slow collectors, service start."""

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time

import httpx
import pytest

pytest.importorskip("a2a", reason="optional pinned A2A SDK is not installed")

import uvicorn  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from test_a2a_peer import envelope  # noqa: E402

from tessera_agent import remote_reasoning_store  # noqa: E402
from tessera_control import a2a_peer  # noqa: E402
from tessera_control.a2a_store import A2AStore  # noqa: E402

HEADERS = {"Authorization": "Bearer fixture", "A2A-Version": "1.0"}
TOKEN_ENV = "TESSERA_A2A_HARDENING_TOKEN"


async def allow(identity, fence):
    return None


@pytest.fixture
def config(tmp_path):
    return {
        "public_url": "http://127.0.0.1:8771/",
        "control_url": "http://127.0.0.1:8765",
        "database": str(tmp_path / "peer.db"),
        "agent_id": "critic",
        "credential_id": "credential",
        "destination": "a2a:references",
        "model": "model",
        "control_token_env": TOKEN_ENV,
        "identities": {
            hashlib.sha256(token).hexdigest(): {
                "tenant": "tenant",
                "agent_id": "agent",
                "project_id": project,
            }
            for token, project in ((b"fixture", "project"), (b"second", "other-project"))
        },
    }


def client_for(config, verifier=allow):
    client = TestClient(a2a_peer.create_peer(config, verifier))
    client.headers.update(HEADERS)
    return client


def rpc(method, params):
    return {"jsonrpc": "2.0", "id": "request-7", "method": method, "params": params}


def send_body(data, message_id="message-1", task_id=""):
    message = {"messageId": message_id, "role": "ROLE_USER", "parts": [{"data": data}]}
    return rpc("SendMessage", {"message": {**message, "taskId": task_id}})


@pytest.mark.parametrize(
    "data",
    [
        5,
        None,
        ["operation", "reference", "authority"],
        [["nested"]],
        {**envelope(), "operation": ["submit"]},
        {**envelope(), "operation": {}},
    ],
)
def test_malformed_envelope_is_invalid_params_with_the_request_id(config, data):
    reply = client_for(config).post("/", json=send_body(data)).json()
    assert reply["id"] == "request-7"
    assert reply["error"]["code"] == -32602
    assert "object" not in reply["error"]["message"]  # no raw Python exception text


@pytest.mark.parametrize("literal", ["Infinity", "NaN", "1e999"])
def test_non_finite_revision_is_invalid_params(config, literal):
    body = json.dumps(send_body(envelope())).replace('"revision": 1,', f'"revision": {literal},')
    reply = client_for(config).post("/", content=body).json()
    assert reply["id"] == "request-7" and reply["error"]["code"] == -32602


@pytest.mark.parametrize(
    "answer,code",
    [
        (httpx.ConnectError("private-host refused"), -32603),
        (httpx.Response(503, text="private-body"), -32603),
        (httpx.Response(429), -32603),
        (httpx.Response(200, text="private-body not json"), -32603),
        (httpx.Response(200, json=["private-body"]), -32603),
        (httpx.Response(403, text="private-body"), -32602),
        (httpx.Response(200, json={"status": "revoked"}), -32602),
    ],
)
def test_authority_outage_is_not_a_denial_and_leaks_nothing(config, monkeypatch, answer, code):
    def control(request):
        if isinstance(answer, Exception):
            raise answer
        return answer

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(control), **kw)
    )
    monkeypatch.setenv(TOKEN_ENV, "synthetic")
    reply = client_for(config, None).post("/", json=send_body(envelope()))
    assert reply.json()["error"]["code"] == code
    assert "private" not in reply.text
    assert A2AStore(config["database"]).list("tenant", "agent")[1] == 0


def test_missing_control_credential_never_names_the_variable(config, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    reply = client_for(config, None).post("/", json=send_body(envelope()))
    assert reply.json()["error"]["code"] == -32603
    assert TOKEN_ENV not in reply.text


def test_unexpected_ledger_error_is_content_free(config, monkeypatch):
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open /private/peer.db")

    for name in ("send", "get", "cancel"):
        monkeypatch.setattr(A2AStore, name, broken)
    client = client_for(config)
    for body in (
        send_body(envelope()),
        rpc("GetTask", {"id": "task"}),
        rpc("CancelTask", {"id": "task"}),
    ):
        reply = client.post("/", json=body)
        assert reply.json()["error"]["code"] == -32603
        assert "/private" not in reply.text


def test_locked_ledger_does_not_stop_the_event_loop(config):
    """The reasoning bridge holds the write lock during a harness call."""
    app = a2a_peer.create_peer(config, allow)

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://peer", headers=HEADERS
        ) as client:
            lock = sqlite3.connect(config["database"])
            try:
                lock.execute("BEGIN IMMEDIATE")
                sending = asyncio.create_task(client.post("/", json=send_body(envelope())))
                await asyncio.sleep(0.2)
                card = await client.get("/.well-known/agent-card.json")
                waiting = not sending.done()
                lock.rollback()
            finally:
                lock.close()
            return card.status_code, waiting, (await sending).json()

    status, waiting, reply = asyncio.run(run())
    assert status == 200 and waiting
    assert "result" in reply


def test_slow_collector_does_not_delay_accepted_requests_or_lose_records(config, monkeypatch):
    release, passes = threading.Event(), []

    def slow_drain(config, identity, task_id, limit):
        assert release.wait(10)
        store = A2AStore(config["database"])
        passes.append(len(store.provenance_outbox("tenant", "agent", task_id)))
        return {"pending": 0}

    monkeypatch.setattr(a2a_peer, "drain_peer_outbox", slow_drain)
    monkeypatch.setattr(a2a_peer, "DELIVERY_WAIT_SECONDS", 0.05)
    config["deliver_provenance"] = True
    with client_for(config) as client:
        started = time.monotonic()
        task = client.post("/", json=send_body(envelope())).json()["result"]["task"]
        result = {**envelope(), "operation": "result"}
        done = client.post("/", json=send_body(result, "message-2", task["id"])).json()
        assert done["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
        assert time.monotonic() - started < 5 and not passes
        release.set()
        deadline = time.monotonic() + 5
        while len(passes) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
    assert passes == [4, 4]  # the pass queued behind the slow one covers the later records


def test_failed_delivery_is_reported_without_failing_the_request(config, monkeypatch, caplog):
    def failing(*args):
        raise ValueError("private detail")

    monkeypatch.setattr(a2a_peer, "drain_peer_outbox", failing)
    config["deliver_provenance"] = True
    with client_for(config) as client, caplog.at_level(logging.WARNING, a2a_peer.__name__):
        assert "result" in client.post("/", json=send_body(envelope())).json()
    assert "records stay pending" in caplog.text and "private detail" not in caplog.text


def test_task_read_is_scoped_to_the_authenticated_project(config):
    client = client_for(config)
    task = client.post("/", json=send_body(envelope())).json()["result"]["task"]
    read = rpc("GetTask", {"id": task["id"]})
    assert client.post("/", json=read).json()["result"]["id"] == task["id"]
    other = client.post("/", json=read, headers={"Authorization": "Bearer second"}).json()
    assert other["error"]["code"] == -32001


def test_sdk_request_logging_stays_off_after_uvicorn_configures_logging(config):
    records = []

    class Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    sdk = logging.getLogger("a2a.server.routes.jsonrpc_dispatcher")
    app = a2a_peer.create_peer(config, allow)
    uvicorn.Config(app)  # applies uvicorn's logging configuration, as uvicorn.run does
    handler = Collect()
    sdk.addHandler(handler)
    try:
        with TestClient(app) as client:
            body = rpc("GetTask", {"id": {"private": "content"}})
            assert client.post("/", headers=HEADERS, json=body).json()["error"]["code"] == -32602
    finally:
        sdk.removeHandler(handler)
    assert not records


@pytest.fixture
def started(monkeypatch):
    served = []
    monkeypatch.setattr(a2a_peer, "refuse_owner_credential", lambda *args: None)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: served.append(kwargs))
    return served


def test_peer_starts_from_a_root_owned_manager_profile(config, tmp_path, monkeypatch, started):
    """systemd LoadCredential= gives the service a root-owned 0440 profile."""
    directory = tmp_path / "credentials"
    directory.mkdir(mode=0o700)
    profile = directory / "profile"
    profile.write_text(json.dumps(config))
    profile.chmod(0o440)

    def as_root(info):
        return os.stat_result((info.st_mode, 1, 1, 1, 0, 0, info.st_size, 0, 0, 0))

    monkeypatch.setattr(remote_reasoning_store, "_fstat", lambda fd: as_root(os.fstat(fd)))
    monkeypatch.setattr(remote_reasoning_store, "_lstat", lambda path: as_root(os.lstat(path)))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(directory))
    a2a_peer.main(["--config", str(profile), "--port", "8772"])
    assert started and started[0]["port"] == 8772


@pytest.mark.parametrize("content,mode", [("{", 0o600), ("{}", 0o644)])
def test_unreadable_profile_exits_without_a_restart_loop(tmp_path, started, capsys, content, mode):
    path = tmp_path / "peer.json"
    path.write_text(content)
    path.chmod(mode)
    assert a2a_peer.main(["--config", str(path)]) == 78  # RestartPreventExitStatus
    assert "config_unreadable" in capsys.readouterr().err
    assert not started

"""Every agent-side entry point refuses an owner principal's token at start (ADR 0202).

The A2A reasoning bridge (``run`` and ``drain-outbox``) and the reasoning supervisor's ``report``
read who their configured token is (``GET /me``) before any tick, store, harness or provenance
write, and refuse a root owner, a person's session, any human-role credential, or an unreadable
``/me``. Synthetic only: fake control endpoints, no network, no model call.
"""

import hashlib
import json

import pytest

import tessera_agent.a2a_reasoning_bridge as bridge_module
import tessera_agent.remote_reasoning_runtime as rr
from tessera_agent.agent_credential_guard import (
    AgentCredentialRefused,
    check_agent_credential,
)

AGENT_TOKEN = "synthetic-agent-token"
AUTHORITY_TOKEN = "synthetic-authority-token"
AGENT_ME = {"kind": "agent", "role": "agent", "credential_id": "cred_agent"}
REFUSED = [
    ({"kind": "local_owner", "role": "human", "parent_id": None}, "owner_credential_refused"),
    ({"kind": "human_session", "role": "human"}, "owner_credential_refused"),
    ({"kind": "agent", "role": "human"}, "owner_credential_refused"),
    (rr.RuntimeBlocked("endpoint_unavailable_or_invalid"), "agent_token_unverified"),
    (["not", "a", "credential"], "agent_token_unverified"),
]


def _reads(me):
    """The whoami reads the guard makes: ``/me``, then the external-agent status if it failed."""
    return ["/me"] + (["/external-agent/status"] if isinstance(me, Exception) else [])


def _private(path, value):
    path.write_text(json.dumps(value) if not isinstance(value, str) else value)
    path.chmod(0o600)
    return path


class FakeEndpoint:
    """A control endpoint whose ``GET /me`` answer depends on the token it holds."""

    replies: dict = {}
    calls: list = []

    def __init__(self, origin, token, destination=None, **_):
        self.token = token
        self.headers = {"Authorization": "Bearer " + token}

    def call(self, method, path, body=None, key=None):
        type(self).calls.append((self.token, method, path))
        reply = type(self).replies[self.token]
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def bridge_world(tmp_path, monkeypatch):
    profile = {
        "control_url": "http://127.0.0.1:9",
        "agent_token_env": "SYNTHETIC_AGENT_TOKEN",
        "destination": "lab",
        "harness_url": "http://127.0.0.1:9",
        "harness_token_env": "SYNTHETIC_HARNESS_TOKEN",
    }
    profile_path = _private(tmp_path / "profile.json", profile)
    mapping = {
        "profile_file": str(profile_path),
        "profile_sha256": hashlib.sha256(profile_path.read_bytes()).hexdigest(),
        "prompt_file": str(_private(tmp_path / "prompt.txt", "Review the claim.")),
    }
    config = {
        "database": str(tmp_path / "peer.sqlite3"),
        "control_url": "http://127.0.0.1:9",
        "control_token_env": "SYNTHETIC_AUTHORITY_TOKEN",
        "destination": "lab",
    }
    monkeypatch.setenv("SYNTHETIC_AGENT_TOKEN", AGENT_TOKEN)
    monkeypatch.setenv("SYNTHETIC_AUTHORITY_TOKEN", AUTHORITY_TOKEN)
    monkeypatch.setenv("SYNTHETIC_HARNESS_TOKEN", "synthetic-harness-token")
    effects = []

    class Endpoint(FakeEndpoint):
        replies = {AGENT_TOKEN: AGENT_ME, AUTHORITY_TOKEN: AGENT_ME}
        calls = []

    def harness(*args, **kwargs):
        effects.append("harness")

    def peer_store(path):
        effects.append("peer_store")
        return object()

    def reasoning_store(path):
        effects.append("run_journal")
        return rr.ReasoningStore(path)

    class Bridge:
        def __init__(self, *args, **kwargs):
            effects.append("bridge")

        def tick(self):
            effects.append("tick")
            return {"state": "completed"}

    def delivery(*args, **kwargs):
        effects.append("delivery")
        raise AssertionError("no provenance delivery in these tests")

    monkeypatch.setattr(bridge_module, "JsonEndpoint", Endpoint)
    monkeypatch.setattr(bridge_module, "OpenCodeV2Reasoning", harness)
    monkeypatch.setattr(bridge_module, "A2AStore", peer_store)
    monkeypatch.setattr(bridge_module, "ReasoningStore", reasoning_store)
    monkeypatch.setattr(bridge_module, "A2AReasoningBridge", Bridge)
    monkeypatch.setattr(bridge_module, "delivery_client", delivery)
    args = [
        "--mapping",
        str(_private(tmp_path / "mapping.json", mapping)),
        "--peer-config",
        str(_private(tmp_path / "peer.json", config)),
    ]
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    return {"args": args, "state": state, "effects": effects, "endpoint": Endpoint}


@pytest.mark.parametrize(("me", "code"), REFUSED)
@pytest.mark.parametrize("which", [AGENT_TOKEN, AUTHORITY_TOKEN])
def test_bridge_run_refuses_an_owner_token_before_any_tick(bridge_world, capsys, me, code, which):
    bridge_world["endpoint"].replies[which] = me
    argv = ["run", *bridge_world["args"], "--state-dir", str(bridge_world["state"])]
    assert bridge_module.main(argv) == rr.EXIT_CONFIG
    captured = capsys.readouterr()
    assert f"configuration error ({code})" in captured.err
    assert AGENT_TOKEN not in captured.err + captured.out
    assert AUTHORITY_TOKEN not in captured.err + captured.out
    assert bridge_world["effects"] == []
    assert not (bridge_world["state"] / "supervisor.lock").exists()
    assert [path for token, _, path in bridge_world["endpoint"].calls if token == which] == (
        _reads(me)
    )


def test_bridge_restart_rechecks_the_token(bridge_world, capsys):
    argv = ["run", *bridge_world["args"], "--state-dir", str(bridge_world["state"])]
    assert bridge_module.main(argv) == 0
    bridge_world["effects"].clear()
    # The token was swapped for the owner's between starts: the restart is refused.
    bridge_world["endpoint"].replies[AGENT_TOKEN] = {"kind": "local_owner", "role": "human"}
    assert bridge_module.main(argv) == rr.EXIT_CONFIG
    assert "owner_credential_refused" in capsys.readouterr().err
    assert bridge_world["effects"] == []


def test_bridge_run_with_an_agent_token_ticks(bridge_world, capsys):
    argv = ["run", *bridge_world["args"], "--state-dir", str(bridge_world["state"])]
    assert bridge_module.main(argv) == 0
    assert json.loads(capsys.readouterr().out) == {"state": "completed"}
    assert bridge_world["effects"] == ["peer_store", "harness", "run_journal", "bridge", "tick"]
    assert bridge_world["endpoint"].calls == [
        (AGENT_TOKEN, "GET", "/me"),
        (AUTHORITY_TOKEN, "GET", "/me"),
    ]


@pytest.mark.parametrize(("me", "code"), REFUSED[:2])
def test_bridge_drain_outbox_refuses_an_owner_token_before_delivery(bridge_world, capsys, me, code):
    bridge_world["endpoint"].replies[AGENT_TOKEN] = me
    assert bridge_module.main(["drain-outbox", *bridge_world["args"]]) == rr.EXIT_CONFIG
    assert f"({code})" in capsys.readouterr().err
    assert bridge_world["effects"] == []


def test_a_missing_authority_token_is_unverified(bridge_world, monkeypatch, capsys):
    monkeypatch.delenv("SYNTHETIC_AUTHORITY_TOKEN")
    argv = ["run", *bridge_world["args"], "--state-dir", str(bridge_world["state"])]
    assert bridge_module.main(argv) == rr.EXIT_CONFIG
    assert "agent_token_unverified" in capsys.readouterr().err
    assert bridge_world["effects"] == []


REPORT_PROFILE = {
    "run_id": "run1",
    "agent": "researcher",
    "grant_id": "grant1",
    "subject_credential_id": "agent1",
    "destination": "lab",
    "project_id": "project1",
    "account_mode": "included-chatgpt-oauth",
    "model": {"providerID": "openai", "id": "model1"},
    "max_steps": 3,
    "max_tokens": 100,
    "max_duration_seconds": 60,
    "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
    "control_url": "http://127.0.0.1:9",
    "agent_token_env": "SYNTHETIC_AGENT_TOKEN",
}


@pytest.mark.parametrize(("me", "code"), REFUSED)
def test_report_refuses_an_owner_token_before_any_provenance_write(
    tmp_path, monkeypatch, capsys, me, code
):
    path = _private(tmp_path / "profile", REPORT_PROFILE)
    monkeypatch.setenv("SYNTHETIC_AGENT_TOKEN", AGENT_TOKEN)

    class Endpoint(FakeEndpoint):
        replies = {AGENT_TOKEN: me}
        calls = []

    def no_provenance(*args, **kwargs):
        raise AssertionError("an owner credential never reaches the provenance collector")

    monkeypatch.setattr(rr, "JsonEndpoint", Endpoint)
    monkeypatch.setattr(rr, "ProvenanceClient", no_provenance)
    argv = ["report", "--profile", str(path), "--state-dir", str(tmp_path / "state")]
    assert rr.main(argv) == rr.EXIT_CONFIG
    captured = capsys.readouterr()
    assert f"configuration error ({code})" in captured.err
    assert AGENT_TOKEN not in captured.err + captured.out
    assert Endpoint.calls == [(AGENT_TOKEN, "GET", path) for path in _reads(me)]


def test_report_without_an_agent_token_is_a_configuration_error(tmp_path, monkeypatch, capsys):
    path = _private(tmp_path / "profile", REPORT_PROFILE)
    monkeypatch.delenv("SYNTHETIC_AGENT_TOKEN", raising=False)
    argv = ["report", "--profile", str(path), "--state-dir", str(tmp_path / "state")]
    assert rr.main(argv) == rr.EXIT_CONFIG
    assert "agent_token_missing" in capsys.readouterr().err


@pytest.mark.parametrize(("me", "code"), REFUSED)
def test_the_shared_guard_reads_only_the_whoami(me, code):
    class Endpoint(FakeEndpoint):
        replies = {AGENT_TOKEN: me}
        calls = []

    with pytest.raises(AgentCredentialRefused) as refused:
        check_agent_credential(Endpoint("http://127.0.0.1:9", AGENT_TOKEN))
    assert refused.value.code == code
    assert Endpoint.calls == [(AGENT_TOKEN, "GET", path) for path in _reads(me)]
    assert AGENT_TOKEN not in str(refused.value)

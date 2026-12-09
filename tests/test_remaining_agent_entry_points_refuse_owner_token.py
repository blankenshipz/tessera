"""The remaining agent-token entry points refuse an owner principal's token at start (ADR 0202).

The campaign submit runner, the stuck-finding loop, the A2A peer service (``serve`` and
``drain-outbox``) and the research service's role adapters read who their configured token is
(``GET /me``) before any journal, ledger, store, listener or control-plane write, and refuse a root
owner, a person's session, any human-role credential, or an unreadable ``/me`` with exit 78 and a
fixed reason code. Also the A2A reasoning bridge's token and ``drain-outbox`` profile checks.
Synthetic only: fake transports, no network, no model call.
"""

import hashlib
import json
import os

import httpx
import pytest

import tessera_agent.a2a_reasoning_bridge as bridge_module
import tessera_agent.remote_reasoning_runtime as rr
import tessera_control.a2a_peer as peer_module
from tessera_agent import agent_credential_guard as legacy_guard
from tessera_agent import campaign_submit_runner, research_service, stuck_loop_runner
from tessera_control import agent_credential_guard as guard
from tessera_mcp.client import ControlClient, ControlError

AGENT_TOKEN = "synthetic-agent-token-value"
AGENT_ME = {"kind": "agent", "role": "agent", "credential_id": "cred_agent"}
OWNER = ({"kind": "local_owner", "role": "human", "parent_id": None}, "owner_credential_refused")
REFUSED = [
    OWNER,
    ({"kind": "human_session", "role": "human"}, "owner_credential_refused"),
    ({"kind": "agent", "role": "human"}, "owner_credential_refused"),
    (ControlError("Control API unavailable"), "agent_token_unverified"),
    (["not", "a", "credential"], "agent_token_unverified"),
]
IDS = ["local_owner", "human_session", "role_human", "unreadable", "not_an_object"]
# The control plane refuses /me to an enrolled external agent (HTTP 403); its status answers.
EXTERNAL_ME = ControlError("Control API denied or rejected request (HTTP 403)")
EXTERNAL_STATUS = {
    "id": "agent_1",
    "credential_id": "cred_external",
    "project_id": "p1",
    "actions": ["proposal:create"],
    "destination": "lab",
    "provenance": "external_agent_caller_attested",
}


def _reads(me):
    """The whoami reads the guard makes: ``/me``, then the external-agent status if it failed."""
    return ["/me"] + (["/external-agent/status"] if isinstance(me, Exception) else [])


def _private(path, value):
    path.write_text(value if isinstance(value, str) else json.dumps(value))
    path.chmod(0o600)
    return path


def _clean(captured):
    return AGENT_TOKEN not in captured.out + captured.err


# ---- the shared guard ------------------------------------------------------------------------


def test_one_shared_guard_with_the_old_import_path():
    assert legacy_guard.check_agent_credential is guard.check_agent_credential
    assert legacy_guard.AgentCredentialRefused is guard.AgentCredentialRefused
    assert guard.EXIT_CREDENTIAL_REFUSED == 78


def test_whoami_endpoint_sends_only_get_me_and_fails_closed():
    seen = []

    def answer(request):
        seen.append((request.method, request.url.path, request.headers["authorization"]))
        return httpx.Response(200, json=AGENT_ME)

    endpoint = guard.WhoamiEndpoint(
        "http://127.0.0.1:9", AGENT_TOKEN, "lab", transport=httpx.MockTransport(answer)
    )
    assert guard.check_agent_credential(endpoint) == AGENT_ME
    assert seen == [("GET", "/me", "Bearer " + AGENT_TOKEN)]
    with pytest.raises(ValueError):
        endpoint.call("POST", "/me")
    denied = guard.WhoamiEndpoint(
        "http://127.0.0.1:9",
        AGENT_TOKEN,
        transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"t": AGENT_TOKEN})),
    )
    with pytest.raises(guard.AgentCredentialRefused) as refused:
        guard.check_agent_credential(denied)
    assert refused.value.code == "agent_token_unverified"
    assert AGENT_TOKEN not in str(refused.value)


class Scripted:
    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def call(self, method, path):
        self.calls.append(path)
        reply = self.replies[path]
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_an_enrolled_external_agent_is_proven_by_its_own_status():
    control = Scripted({"/me": EXTERNAL_ME, "/external-agent/status": EXTERNAL_STATUS})
    assert guard.check_agent_credential(control) == EXTERNAL_STATUS
    assert control.calls == ["/me", "/external-agent/status"]


@pytest.mark.parametrize(
    "status",
    [
        {**EXTERNAL_STATUS, "provenance": "something_else"},
        {key: v for key, v in EXTERNAL_STATUS.items() if key != "credential_id"},
        {**EXTERNAL_STATUS, "credential_id": ""},
        ["not", "a", "status"],
        ControlError("Control API denied or rejected request (HTTP 403)"),
    ],
    ids=["other_provenance", "no_credential", "empty_credential", "not_an_object", "denied"],
)
def test_a_status_that_does_not_prove_an_enrolled_agent_is_unverified(status):
    control = Scripted({"/me": EXTERNAL_ME, "/external-agent/status": status})
    with pytest.raises(guard.AgentCredentialRefused) as refused:
        guard.check_agent_credential(control)
    assert refused.value.code == "agent_token_unverified"


def test_a_readable_owner_me_is_never_rescued_by_the_status_route():
    owner = {"kind": "local_owner", "role": "human"}
    control = Scripted({"/me": owner, "/external-agent/status": EXTERNAL_STATUS})
    with pytest.raises(guard.AgentCredentialRefused) as refused:
        guard.check_agent_credential(control)
    assert refused.value.code == "owner_credential_refused"
    assert control.calls == ["/me"]


@pytest.mark.parametrize(
    ("url", "token", "code"),
    [
        ("http://127.0.0.1:9", "", "agent_token_missing"),
        ("http://127.0.0.1:9", "bad\x01token", "agent_token_unverified"),
        ("http://control.example", AGENT_TOKEN, "agent_token_unverified"),
        ("https://user:pw@control.example", AGENT_TOKEN, "agent_token_unverified"),
    ],
)
def test_whoami_endpoint_refuses_before_sending(url, token, code):
    with pytest.raises(guard.AgentCredentialRefused) as refused:
        guard.WhoamiEndpoint(url, token)
    assert refused.value.code == code


# ---- control-client runners (submit runner, stuck loop) --------------------------------------


@pytest.fixture
def control_env(tmp_path, monkeypatch):
    token = _private(tmp_path / "agent-token", AGENT_TOKEN)
    monkeypatch.setenv("TESSERA_CONTROL_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("TESSERA_AGENT_TOKEN_FILE", str(token))
    monkeypatch.setenv("TESSERA_PROJECT_ID", "p1")
    monkeypatch.setenv("TESSERA_AGENT_DESTINATION", "lab")
    monkeypatch.delenv("TESSERA_CONTROL_CA_FILE", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    world = {"me": AGENT_ME, "calls": []}

    async def request(self, method, path, **kwargs):
        world["calls"].append((method, path.split("?")[0]))
        if path in {"/me", "/external-agent/status"}:
            reply = world["me"] if path == "/me" else world.get("status", world["me"])
            if isinstance(reply, Exception):
                raise reply
            return reply
        if method == "GET":
            return {"submission_approvals": [], "findings": []}
        raise AssertionError("no control write in these tests")

    monkeypatch.setattr(ControlClient, "_request", request)
    return world


def _submit_main(tmp_path):
    journal = tmp_path / "journal.jsonl"
    argv = ["--journal", str(journal), "--kill-switch", str(tmp_path / "kill"), "--once"]
    return campaign_submit_runner.main(argv), journal


@pytest.mark.parametrize(("me", "code"), REFUSED, ids=IDS)
def test_submit_runner_refuses_an_owner_token_before_the_journal(
    control_env, tmp_path, capsys, me, code
):
    control_env["me"] = me
    exit_code, journal = _submit_main(tmp_path)
    captured = capsys.readouterr()
    assert exit_code == 78
    assert f"tessera-submit-runner: configuration error ({code})" in captured.err
    assert _clean(captured)
    assert not journal.exists()
    assert control_env["calls"] == [("GET", path) for path in _reads(me)]


def test_submit_runner_with_an_agent_token_runs(control_env, tmp_path, capsys):
    exit_code, journal = _submit_main(tmp_path)
    assert exit_code == 0
    assert control_env["calls"][0] == ("GET", "/me")
    assert len(control_env["calls"]) > 1  # the scheduled pass then lists pending submissions
    assert journal.exists() and AGENT_TOKEN not in journal.read_text()
    assert _clean(capsys.readouterr())


def test_submit_runner_accepts_an_enrolled_external_agent(control_env, tmp_path, capsys):
    control_env.update(me=EXTERNAL_ME, status=EXTERNAL_STATUS)
    exit_code, journal = _submit_main(tmp_path)
    assert exit_code == 0 and journal.exists()
    assert control_env["calls"][:2] == [("GET", "/me"), ("GET", "/external-agent/status")]
    assert _clean(capsys.readouterr())


def _stuck_main(tmp_path):
    policy = _private(tmp_path / "policy.json", {"enabled": True, "project_id": "p1"})
    journal, ledger = tmp_path / "journal.jsonl", tmp_path / "ledger.sqlite"
    argv = ["--policy", str(policy), "--journal", str(journal), "--ledger", str(ledger)]
    argv += ["--kill-switch", str(tmp_path / "kill"), "--once"]
    code = stuck_loop_runner.main(argv, environ={"TESSERA_PROJECT_ID": "p1"}, sleep=lambda s: None)
    return code, journal, ledger


@pytest.mark.parametrize(("me", "code"), REFUSED, ids=IDS)
def test_stuck_loop_refuses_an_owner_token_before_journal_or_ledger(
    control_env, tmp_path, capsys, me, code
):
    control_env["me"] = me
    exit_code, journal, ledger = _stuck_main(tmp_path)
    captured = capsys.readouterr()
    assert exit_code == 78
    assert f"tessera-stuck-loop: configuration error ({code})" in captured.err
    assert _clean(captured)
    assert not journal.exists() and not ledger.exists()
    assert control_env["calls"] == [("GET", path) for path in _reads(me)]


def test_stuck_loop_with_an_agent_token_ticks(control_env, tmp_path, capsys):
    exit_code, journal, ledger = _stuck_main(tmp_path)
    assert exit_code == stuck_loop_runner.EXIT_STOPPED
    assert control_env["calls"][0] == ("GET", "/me")
    assert ("GET", "/projects/p1/campaign-stuck") in control_env["calls"]
    assert journal.exists() and ledger.exists()
    assert _clean(capsys.readouterr())


def test_stuck_loop_accepts_an_enrolled_external_agent(control_env, tmp_path, capsys):
    control_env.update(me=EXTERNAL_ME, status=EXTERNAL_STATUS)
    exit_code, journal, ledger = _stuck_main(tmp_path)
    assert exit_code == stuck_loop_runner.EXIT_STOPPED and journal.exists()
    assert control_env["calls"][:2] == [("GET", "/me"), ("GET", "/external-agent/status")]
    assert _clean(capsys.readouterr())


# ---- A2A peer service ------------------------------------------------------------------------


@pytest.fixture
def peer_world(tmp_path, monkeypatch):
    import uvicorn

    config = {
        "database": str(tmp_path / "peer.sqlite3"),
        "control_url": "http://127.0.0.1:9",
        "public_url": "http://127.0.0.1:8771",
        "control_token_env": "SYNTHETIC_A2A_CONTROL_TOKEN",
        "destination": "lab",
    }
    monkeypatch.setenv("SYNTHETIC_A2A_CONTROL_TOKEN", AGENT_TOKEN)
    world = {"me": AGENT_ME, "calls": [], "effects": [], "config": config, "tmp": tmp_path}

    class Whoami:
        def __init__(self, url, token, destination=None):
            self.token = token

        def call(self, method, path):
            world["calls"].append((self.token, method, path))
            reply = world["me"] if path == "/me" else world.get("status", world["me"])
            if isinstance(reply, Exception):
                raise reply
            return reply

    def drain(*args, **kwargs):
        world["effects"].append("drain")
        return {"outbox_fully_acknowledged": True}

    monkeypatch.setattr(peer_module, "WhoamiEndpoint", Whoami)
    monkeypatch.setattr(peer_module, "drain_peer_outbox", drain)
    monkeypatch.setattr(peer_module, "create_peer", lambda c: world["effects"].append("peer"))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: world["effects"].append("listen"))
    return world


def _peer_main(world, command):
    path = _private(world["tmp"] / "peer.json", world["config"])
    argv = [command, "--config", str(path)]
    if command == "drain-outbox":
        argv += ["--task-id", "t1", "--sender-id", "s1", "--tenant", "o1", "--project-id", "p1"]
    return peer_module.main(argv)


@pytest.mark.parametrize("command", ["serve", "drain-outbox"])
@pytest.mark.parametrize(("me", "code"), REFUSED, ids=IDS)
def test_a2a_peer_refuses_an_owner_token_before_store_or_listener(
    peer_world, capsys, command, me, code
):
    peer_world["me"] = me
    assert _peer_main(peer_world, command) == 78
    captured = capsys.readouterr()
    assert f"tessera-a2a-peer: configuration error ({code})" in captured.err
    assert _clean(captured)
    assert peer_world["effects"] == []
    assert not os.path.exists(peer_world["config"]["database"])
    assert peer_world["calls"] == [(AGENT_TOKEN, "GET", path) for path in _reads(me)]


@pytest.mark.parametrize(
    ("command", "effects"), [("serve", ["peer", "listen"]), ("drain-outbox", ["drain"])]
)
def test_a2a_peer_with_an_agent_token_starts(peer_world, capsys, command, effects):
    assert _peer_main(peer_world, command) in (0, None)
    assert peer_world["effects"] == effects
    assert peer_world["calls"] == [(AGENT_TOKEN, "GET", "/me")]
    assert _clean(capsys.readouterr())


def test_a2a_peer_accepts_an_enrolled_external_agent(peer_world, capsys):
    peer_world.update(me=EXTERNAL_ME, status=EXTERNAL_STATUS)
    assert _peer_main(peer_world, "serve") is None
    assert peer_world["effects"] == ["peer", "listen"]
    assert [path for _, _, path in peer_world["calls"]] == ["/me", "/external-agent/status"]
    assert _clean(capsys.readouterr())


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"control_token_env": None}, "agent_token_missing"),
        ({"control_token_env": "SYNTHETIC_UNSET_TOKEN"}, "agent_token_missing"),
        ({"control_url": "http://control.example"}, "agent_token_unverified"),
        ({"control_url": "https://u:p@control.example"}, "agent_token_unverified"),
    ],
)
def test_a2a_peer_refuses_a_missing_token_or_unsafe_url_without_sending(
    peer_world, monkeypatch, capsys, change, code
):
    monkeypatch.delenv("SYNTHETIC_UNSET_TOKEN", raising=False)
    peer_world["config"].update(change)
    assert _peer_main(peer_world, "serve") == 78
    captured = capsys.readouterr()
    assert f"({code})" in captured.err and _clean(captured)
    assert peer_world["calls"] == [] and peer_world["effects"] == []


# ---- research service ------------------------------------------------------------------------


@pytest.mark.parametrize(("me", "code"), REFUSED[:3], ids=IDS[:3])
def test_research_service_reports_the_fixed_code_and_starts_nothing(
    tmp_path, monkeypatch, capsys, me, code
):
    events = []

    def refused_journey(*args):
        events.append("construct")
        raise guard.AgentCredentialRefused(code)

    monkeypatch.setattr(research_service, "private_file", lambda path: b"{}")
    monkeypatch.setattr(
        research_service,
        "production_factory",
        lambda **kwargs: type("F", (), {"close": lambda self: events.append("close")})(),
    )
    monkeypatch.setattr(research_service, "create_journey", refused_journey)
    argv = ["--config", str(tmp_path / "references"), "--state-dir", str(tmp_path / "state")]
    assert research_service.main(argv) == 78
    captured = capsys.readouterr()
    assert f"tessera-research: configuration error ({code})" in captured.err
    assert events == ["construct", "close"]
    assert not (tmp_path / "state").exists()


# ---- A2A reasoning bridge: token and drain-outbox profile checks -----------------------------


@pytest.fixture
def bridge_args(tmp_path, monkeypatch):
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
        "destination": "lab",
    }
    monkeypatch.setenv("SYNTHETIC_AGENT_TOKEN", AGENT_TOKEN)
    effects, calls = [], []

    class Endpoint(rr.JsonEndpoint):
        def call(self, method, path, body=None, key=None):
            calls.append((method, path))
            return AGENT_ME

    monkeypatch.setattr(bridge_module, "JsonEndpoint", Endpoint)
    monkeypatch.setattr(bridge_module, "A2AStore", lambda path: effects.append("peer_store"))
    monkeypatch.setattr(
        bridge_module, "delivery_client", lambda *a, **k: effects.append("delivery")
    )
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    return {
        "tmp": tmp_path,
        "mapping": mapping,
        "config": config,
        "profile": profile,
        "state": state,
        "effects": effects,
        "calls": calls,
    }


def _bridge_main(world, command):
    tmp = world["tmp"]
    argv = [
        command,
        "--mapping",
        str(_private(tmp / "mapping.json", world["mapping"])),
        "--peer-config",
        str(_private(tmp / "peer.json", world["config"])),
    ]
    if command == "run":
        argv += ["--state-dir", str(world["state"])]
    return bridge_module.main(argv)


@pytest.mark.parametrize("command", ["run", "drain-outbox"])
@pytest.mark.parametrize(
    ("token", "code"),
    [(None, "agent_token_missing"), ("bad\x01" + AGENT_TOKEN, "agent_token_unverified")],
)
def test_bridge_unset_or_invalid_agent_token_is_a_fixed_code_not_a_traceback(
    bridge_args, monkeypatch, capsys, command, token, code
):
    if token is None:
        monkeypatch.delenv("SYNTHETIC_AGENT_TOKEN")
    else:
        monkeypatch.setenv("SYNTHETIC_AGENT_TOKEN", token)
    assert _bridge_main(bridge_args, command) == 78
    captured = capsys.readouterr()
    assert f"tessera-a2a-bridge: configuration error ({code})" in captured.err
    assert "Traceback" not in captured.err and _clean(captured)
    assert bridge_args["effects"] == [] and bridge_args["calls"] == []


@pytest.mark.parametrize(
    "tamper",
    [
        lambda w: w["mapping"].update(profile_sha256="0" * 64),
        lambda w: w["mapping"].pop("profile_sha256"),
        lambda w: w["config"].update(control_url="https://elsewhere.example"),
    ],
    ids=["digest_changed", "digest_missing", "control_url_differs"],
)
def test_bridge_drain_outbox_checks_the_profile_before_any_whoami(bridge_args, capsys, tamper):
    tamper(bridge_args)
    assert _bridge_main(bridge_args, "drain-outbox") == 78
    captured = capsys.readouterr()
    assert "configuration error (delivery_profile_changed)" in captured.err
    assert _clean(captured)
    assert bridge_args["calls"] == [] and bridge_args["effects"] == []


def test_bridge_drain_outbox_with_the_approved_profile_checks_the_token_then_delivers(
    bridge_args, monkeypatch, capsys
):
    class Client:
        def __enter__(self):
            bridge_args["effects"].append("delivery")
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(bridge_module, "delivery_client", lambda *a: Client())
    monkeypatch.setattr(
        bridge_module,
        "drain_outbox",
        lambda *a, **k: {"outbox_fully_acknowledged": True},
    )
    assert _bridge_main(bridge_args, "drain-outbox") == 0
    assert bridge_args["calls"] == [("GET", "/me")]
    assert bridge_args["effects"] == ["peer_store", "delivery"]
    assert _clean(capsys.readouterr())

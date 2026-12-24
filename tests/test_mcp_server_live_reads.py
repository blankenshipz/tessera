"""main(): decision-only servers make no live scope read; every other start reads once."""

from __future__ import annotations

import inspect
import logging
import time

import anyio
import httpx
import pytest

from tessera_mcp import server as module
from tessera_mcp.client import ControlClient

RETENTION = frozenset({"retention:read", "retention:apply"})


@pytest.fixture(autouse=True)
def _restore_logging():
    """main() disables logging for the whole process; later tests still need theirs."""
    previous = logging.root.manager.disable
    yield
    logging.disable(previous)


@pytest.fixture
def harness(tmp_path, monkeypatch):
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
    reads: list = []

    class Stub:
        def run(self, transport):
            return None

    monkeypatch.setattr(module, "create_server", lambda client, **kw: built.append(kw) or Stub())

    def set_live(actions):
        def fake(client):
            reads.append(1)
            return frozenset(actions)

        monkeypatch.setattr(module, "_live_actions", fake)

    set_live(RETENTION)
    return built, reads, set_live


@pytest.mark.parametrize(
    "flag",
    [
        "--approval-tool",
        "--review-decision-tool",
        "--person-enrollment-tool",
        "--model-spend-resolve-tool",
        "--licence-policy-revoke-tool",
        "--reasoning-grant-tool",
        "--agent-talk-tools",
    ],
)
def test_each_decision_flag_alone_makes_no_live_read(harness, flag):
    built, reads, _ = harness
    assert module.main([flag]) == 0
    assert reads == []
    assert "retention_actions" not in built[0]
    assert "storage_retention_tool" not in built[0]


def test_default_server_reads_live_scopes_once_and_exposes_held_retention(harness):
    built, reads, set_live = harness
    set_live({"retention:read"})
    assert module.main([]) == 0
    assert reads == [1]
    assert built[0]["retention_actions"] == frozenset({"retention:read"})


def test_default_server_without_retention_scopes_exposes_none(harness):
    built, reads, set_live = harness
    set_live(set())
    assert module.main([]) == 0
    assert reads == [1]
    assert "retention_actions" not in built[0]


def test_explicit_campaign_flag_still_reads_once(harness):
    built, reads, _ = harness
    assert module.main(["--campaign-tools"]) == 0
    assert reads == [1]
    assert built[0]["retention_actions"] == RETENTION


def test_approval_with_storage_retention_reads_and_registers_held_scopes(harness):
    built, reads, set_live = harness
    set_live({"retention:read"})
    assert module.main(["--approval-tool", "--storage-retention-tool"]) == 0
    assert reads == [1]
    assert built[0]["approval_tool"] is True
    assert built[0]["storage_retention_tool"] is True
    assert built[0]["retention_actions"] == frozenset({"retention:read"})


# -- the real read, over a mock transport ----------------------------------------------------

LIVE_ACTIONS = module._live_actions


@pytest.fixture
def wire(harness, monkeypatch):
    built, _, _ = harness
    monkeypatch.setattr(module, "_live_actions", LIVE_ACTIONS)
    # Installed module packages would add a module read; the outcome must not depend on them.
    monkeypatch.setenv("TESSERA_TRADING_PLUGINS", "off")
    monkeypatch.setenv("TESSERA_MODULE_PLUGINS", "off")
    requests: list = []

    def use(handler):
        def counted(request):
            requests.append(request.url.path)
            return handler(request)

        async def counted_async(request):
            requests.append(request.url.path)
            return await handler(request)

        chosen = counted_async if inspect.iscoroutinefunction(handler) else counted
        monkeypatch.setattr(
            module,
            "ControlClient",
            lambda config: ControlClient(config, httpx.MockTransport(chosen)),
        )

    return built, requests, use


ALL_GROUPS = [
    "campaign:read",
    "review:read",
    "provider_trust:read",
    "model_spend:read",
    "retention:read",
    "modules:read",
    "experiments:read",
    "data:read",
]


def test_one_status_read_decides_every_optional_group(wire, capsys):
    built, requests, use = wire
    use(lambda request: httpx.Response(200, json={"actions": ALL_GROUPS}))
    assert module.main([]) == 0
    assert requests == ["/external-agent/status"]
    (flags,) = built
    assert flags["campaign_tools"] is True and flags["campaign_actions"] == frozenset(ALL_GROUPS)
    assert flags["provider_trust_tools"] is True and flags["model_spend_tools"] is True
    assert flags["review_actions"] == {"review:read"}
    assert flags["retention_actions"] == {"retention:read"}
    assert flags["module_actions"] == {"modules:read"}
    assert flags["experiment_actions"] == {"experiments:read"}
    assert flags["data_actions"] == {"data:read"}
    assert capsys.readouterr().err == ""


def test_a_decision_only_server_sends_no_request_at_all(wire, capsys):
    built, requests, use = wire
    use(lambda request: pytest.fail("no request expected"))
    assert module.main(["--approval-tool"]) == 0
    assert requests == [] and built == [{"campaign_tools": False, "approval_tool": True}]
    assert capsys.readouterr().err == ""


def _down(request):
    raise httpx.ConnectError("secret-detail", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        _down,
        lambda request: httpx.Response(500, json={"detail": "secret-detail"}),
        lambda request: httpx.Response(200, content=b"secret-detail"),
        lambda request: httpx.Response(200, json={"secret-detail": 1}),
    ],
)
def test_a_failed_read_starts_without_optional_tools_and_says_why(wire, capsys, handler):
    built, requests, use = wire
    use(handler)
    assert module.main([]) == 0
    assert len(requests) == 1 and built == [{"campaign_tools": False}]
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout is the protocol stream
    assert captured.err == module.SCOPE_READ_FAILED + "\n"
    for leak in ("secret-detail", "synthetic-token", "127.0.0.1", "http"):
        assert leak not in captured.err
    assert "not registered" in captured.err and "Restart" in captured.err


def test_a_hanging_control_plane_does_not_hold_up_the_start(wire, monkeypatch, capsys):
    built, requests, use = wire

    async def hang(request):
        await anyio.sleep(60)

    use(hang)
    assert module.SCOPE_READ_DEADLINE_SECONDS <= 10  # well inside the harness's 30 s
    monkeypatch.setattr(module, "SCOPE_READ_DEADLINE_SECONDS", 0.2)
    started = time.monotonic()
    assert module.main([]) == 0
    assert time.monotonic() - started < 10
    assert len(requests) == 1 and built == [{"campaign_tools": False}]
    assert capsys.readouterr().err == module.SCOPE_READ_FAILED + "\n"

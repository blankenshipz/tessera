"""Trading MCP tools in a real, separate ``tessera-mcp`` process.

A real ``tessera serve`` process and real ``tessera-mcp`` stdio processes, with the Trading
packages installed as the installer would leave them (their own entry points). ``tessera-mcp`` has
no module registry of its own, so what it lists must follow what the control API answers.
Synthetic credentials, loopback only; no vendor data is read.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from mcp_required import require_mcp

require_mcp()

from campaign_fixture import Env  # noqa: E402
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from tessera_control import trading_plugins  # noqa: E402
from tessera_mcp import server as srv  # noqa: E402
from tessera_mcp.client import ControlClient  # noqa: E402
from tessera_mcp.config import Config  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("tessera-trading", "tessera-trading-securitymaster")
MODULE = "/modules/tessera.trading"
STATUS = "tessera_trading_secmaster_status"
SERVE = "from tessera_control.cli import main; raise SystemExit(main())"


def _install(site: Path) -> None:
    """The metadata an installer writes for each package: the same entry points, from its own
    ``pyproject.toml``. The code is imported from the package source tree."""
    for name in PACKAGES:
        project = tomllib.loads((ROOT / "packages" / name / "pyproject.toml").read_text())[
            "project"
        ]
        info = site / f"{name.replace('-', '_')}-{project['version']}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {project['version']}\n"
        )
        (info / "entry_points.txt").write_text(
            "".join(
                f"[{group}]\n" + "".join(f"{key} = {value}\n" for key, value in entries.items())
                for group, entries in project["entry-points"].items()
            )
        )


class Instance:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        site = tmp / "site"
        _install(site)
        self.env = Env(tmp)
        self.env.human()
        # This tree first: an editable install in the interpreter may point at another checkout.
        # Every package's source: the installed ones import others (the security master needs the
        # historical-data and EDGAR packages), and a plugin that cannot import is skipped.
        paths = [ROOT / "src", *sorted((ROOT / "packages").glob("*/src")), site]
        self.child = {k: v for k, v in os.environ.items() if not k.startswith("TESSERA_")}
        self.child["PYTHONPATH"] = os.pathsep.join(str(path) for path in paths)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.origin = f"http://127.0.0.1:{port}"
        self.log = tmp / "serve.log"
        with self.log.open("w") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-c", SERVE, "serve", "--state-dir", str(self.env.state)]
                + ["--port", str(port)],
                env=self.child,
                stdout=log,
                stderr=log,
            )
        self.http = httpx.Client(
            base_url=self.origin,
            headers={"Authorization": "Bearer synthetic-human-token-" + "x" * 30},
            trust_env=False,
            timeout=30,
        )
        self.keys = 0

    def wait_ready(self) -> None:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            assert self.process.poll() is None, self.log.read_text()[-2000:]
            try:
                if self.http.get("/health/ready").status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        raise AssertionError("control did not become ready: " + self.log.read_text()[-2000:])

    def _post(self, path: str, body: dict) -> dict:
        self.keys += 1
        answer = self.http.post(path, json=body, headers={"Idempotency-Key": f"k{self.keys}"})
        assert answer.status_code in (200, 201), answer.text
        return answer.json()

    def set_module(self, on: bool) -> None:
        """A person enables or disables the module through the ordinary propose and approve."""
        found = self.http.get(MODULE).json()
        if found["active"] is not on:
            body = {}
            if on and found["state"] is None:
                body = {"config": {"mode": "data_only"}}
            proposal = self._post(f"{MODULE}/{'enable' if on else 'disable'}", body)
            self._post(
                f"/modules/proposals/{proposal['id']}/approve",
                {"expected_proposal_digest": proposal["proposal_digest"], "accept_impact": True},
            )
        assert self.http.get(MODULE).json()["active"] is on

    @asynccontextmanager
    async def mcp(self, name: str, scopes: list[str], errors: Path, **env: str):
        """A new ``tessera-mcp`` process for an agent credential with ``scopes``."""
        self.env.agent(scopes, name=name)
        token = self.tmp / f"{name}.token"
        token.write_text(f"synthetic-{name}-token-" + "x" * 30)
        token.chmod(0o600)
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "tessera_mcp.server"],
            env={
                **self.child,
                "TESSERA_CONTROL_URL": self.origin,
                "TESSERA_AGENT_TOKEN_FILE": str(token),
                "TESSERA_PROJECT_ID": self.env.project["id"],
                "TESSERA_AGENT_DESTINATION": "planner.local",
                **env,
            },
        )
        with errors.open("w") as stream:
            async with stdio_client(parameters, errlog=stream) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session

    def close(self) -> None:
        self.http.close()
        self.process.terminate()
        try:
            self.process.wait(20)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(20)


@pytest.fixture(scope="module")
def instance(tmp_path_factory):
    found = Instance(tmp_path_factory.mktemp("trading-oop"))
    try:
        found.wait_ready()
        yield found
    finally:
        found.close()


async def _tools(session) -> set[str]:
    return {tool.name for tool in (await session.list_tools()).tools}


def _trading(names: set[str]) -> set[str]:
    return {name for name in names if name.startswith("tessera_trading_")}


BOTH = ["data:read", "modules:read"]


def test_enabled_on_control_lists_the_tools_and_a_later_disable_refuses_at_use(instance, tmp_path):
    instance.set_module(True)
    errors = tmp_path / "stderr"

    async def journey():
        async with instance.mcp("reader-on", BOTH, errors) as session:
            names = await _tools(session)
            enabled = await session.call_tool(STATUS, {})
            instance.set_module(False)  # the tool stays listed; the route decides
            disabled = await session.call_tool(STATUS, {})
            return names, enabled, disabled

    names, enabled, disabled = asyncio.run(journey())
    assert STATUS in _trading(names)
    # Scope still gates each tool: data:read lists no proposal tool.
    assert not [name for name in _trading(names) if "propose" in name or "withdraw" in name]
    assert "trading_module_disabled" not in enabled.content[0].text
    assert disabled.isError is True
    assert "Refused (HTTP 409): trading_module_disabled" in disabled.content[0].text
    assert errors.read_text() == ""


def test_not_enabled_on_control_lists_none_and_is_not_an_error(instance, tmp_path):
    instance.set_module(False)
    errors = tmp_path / "stderr"

    async def journey():
        async with instance.mcp("reader-off", BOTH, errors) as session:
            return await _tools(session)

    names = asyncio.run(journey())
    assert _trading(names) == set()
    assert any(name.startswith("tessera_data") for name in names)  # core data tools stay
    assert errors.read_text() == ""


def test_an_answer_that_cannot_be_read_lists_none_and_says_why(instance, tmp_path):
    """Fail closed: enabled on control, but this credential may not read modules."""
    instance.set_module(True)
    errors = tmp_path / "stderr"

    async def journey():
        async with instance.mcp("reader-blind", ["data:read"], errors) as session:
            return await _tools(session)

    names = asyncio.run(journey())
    assert _trading(names) == set() and any(name.startswith("tessera_data") for name in names)
    said = errors.read_text()
    assert said.strip() == srv.TRADING_READ_FAILED and "modules:read" in said
    assert instance.origin not in said and "synthetic" not in said


# -- the decision itself, in process -----------------------------------------------------------


def _client(tmp_path, handler):
    reference = tmp_path / "token"
    reference.write_text("synthetic-agent-token")
    reference.chmod(0o600)
    return ControlClient(
        Config("http://127.0.0.1:8765", reference, "proj1", "dest"), httpx.MockTransport(handler)
    )


@pytest.mark.parametrize(
    "status,body,active",
    [
        (200, {"enabled": True, "active": True}, True),
        (200, {"enabled": True, "active": False}, False),  # enabled, but its routes refuse
        (200, {"enabled": True, "active": "yes"}, False),
        (200, {}, False),
        (200, [], False),
        (403, {}, False),
        (404, {}, False),
        (500, {}, False),
    ],
)
def test_only_an_explicit_active_answer_counts(tmp_path, capsys, status, body, active):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(status, json=body)

    assert srv._trading_active(_client(tmp_path, handler)) is active
    assert paths == [MODULE]
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout is the protocol stream


def test_the_control_answer_applies_only_while_registering(monkeypatch):
    seen = []

    class Entry:
        name = value = "fake"

        def load(self):
            def register(server, client, actions):
                seen.append(trading_plugins.trading_enabled())
                raise RuntimeError("also when a tool set fails")

            return register

    monkeypatch.setattr(trading_plugins, "_entry_points", lambda group: [Entry()])
    monkeypatch.delenv(trading_plugins.DISABLE_ENV, raising=False)
    register = trading_plugins.register_trading_mcp_tools
    held = frozenset({"data:read"})
    assert register(object(), object(), held, enabled=True) == [] and seen == [True]
    assert trading_plugins.trading_enabled() is False  # this process's own registry again
    assert register(object(), object(), held, enabled=False) == [] and seen == [True]
    register(object(), object(), held)
    assert seen == [True, False]

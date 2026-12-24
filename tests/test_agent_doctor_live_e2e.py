"""The real ``tessera agent doctor`` against a real control server on loopback, and real files.

Nothing is injected: the command's own transport, 0600 header files, uvicorn, the real app with its
access checks and database, the shipped agent template and a manifest written by the real
``tessera mcp manifest --agent-view``. ``test_agent_doctor.py`` covers the broken servers and files.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp_required import require_mcp
from test_agent_talk_cli_live_e2e import AGENT, EVIL, SRC, World

from tessera_agent.model_destinations import FORBIDDEN_ENVIRONMENT
from tessera_control.agent_doctor import MANIFEST_NAME
from tessera_control.cli import main

require_mcp()  # the hosted agent and ``tessera mcp manifest`` import it

TEMPLATES = Path(__file__).resolve().parents[1] / "deploy/remote-agent-platform/agents"
KEY = "synthetic-planted-api-key"


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    for name in FORBIDDEN_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def world(tmp_path):
    found = World(tmp_path)
    token = found.env.other_org_human()["token"]
    header = found.headers / "outsider"
    header.touch(mode=0o600)
    header.write_text(f"Authorization: Bearer {token}\n", encoding="utf-8")
    yield found
    found.stop()


@pytest.fixture
def doctor(world, capsys):
    """``tessera agent doctor`` as the installed command runs it, in both formats.

    Every token of the fixture starts with ``synthetic-``, so every run also checks for a leak.
    """

    def call(*words, who="person"):
        argv = world.argv("doctor", *map(str, words), who=who)
        code = main(argv)
        text = capsys.readouterr()
        assert main([*argv, "--json"]) == code
        blob = capsys.readouterr()
        assert "synthetic-" not in text.out + text.err + blob.out + blob.err
        assert (text.err, blob.err) == ("", "") and "\x1b" not in text.out + blob.out
        return code, _checks(blob.out, code), text.out

    return call


def _checks(out: str, code: int) -> dict[str, dict]:
    result = json.loads(out)
    assert result["ok"] is (code == 0)
    return {check["id"]: check for check in result["checks"]}


def _statuses(checks: dict[str, dict], *names: str) -> list[str]:
    return [checks[name]["status"] for name in names]


@pytest.fixture(scope="module")
def manifest(tmp_path_factory) -> str:
    path = tmp_path_factory.mktemp("manifest") / MANIFEST_NAME
    assert main(["mcp", "manifest", "--agent-view", "--out", str(path)]) == 0
    return path.read_text(encoding="utf-8")


@pytest.fixture
def agents(tmp_path, world, manifest) -> Path:
    """An agents directory as the guide tells an operator to make it."""
    directory = tmp_path / "agents"
    directory.mkdir(mode=0o755)
    texts = {
        name: (TEMPLATES / name).read_text(encoding="utf-8").replace("PROJECT_ID", world.project_id)
        for name in (f"{AGENT}.json", f"{AGENT}.policy.json")
    }
    for name, text in {**texts, MANIFEST_NAME: manifest}.items():
        (directory / name).write_text(text, encoding="utf-8")
        (directory / name).chmod(0o644)
    return directory


def test_a_complete_setup_passes_every_check(world, doctor, agents, tmp_path):
    world.report("idle")
    state = tmp_path / "host-state"
    state.mkdir(mode=0o700)
    files = ["--agents-dir", agents, "--trusted-uid", os.getuid(), "--state-dir", state]
    before = world.env.query("SELECT count(*) FROM events")[0][0]

    code, checks, text = doctor(*files)
    assert code == 0 and {check["status"] for check in checks.values()} == {"pass"}, text
    assert checks["agents.files"]["message"].startswith("1 agent profile and policy pair(s)")
    tools = len(json.loads((agents / MANIFEST_NAME).read_text())["tools"])
    assert tools > 0 and f"lists {tools} tool(s)" in checks["agents.manifest"]["message"]
    assert checks["hosted.agents"]["message"].startswith("1 agent(s) listed; 1 reported within")
    assert "0 warnings, 0 failed" in text and "hint:" not in text
    # Read-only: neither control's event log nor the local directories changed.
    assert world.env.query("SELECT count(*) FROM events")[0][0] == before
    assert list(state.iterdir()) == [] and len(list(agents.iterdir())) == 3

    # Mistakes in the same real files: a policy others may write to, and a cut-off manifest.
    (agents / f"{AGENT}.policy.json").chmod(0o666)
    whole = (agents / MANIFEST_NAME).read_text(encoding="utf-8")
    (agents / MANIFEST_NAME).write_text(whole[: len(whole) // 2], encoding="utf-8")
    code, checks, _ = doctor(*files)
    assert code == 1 and "[writable_by_others]" in checks["agents.files"]["message"]
    assert "not JSON" in checks["agents.manifest"]["message"]
    assert "tessera mcp manifest --agent-view" in checks["agents.manifest"]["hint"]
    assert _statuses(checks, "control.live", "owner.access") == ["pass", "pass"]


def test_only_an_owner_credential_of_this_project_is_accepted(world, doctor):
    # An enrolled person's session of the owner's organization counts as an owner here.
    code, checks, _ = doctor()
    healthy = ("control.live", "control.ready", "owner.header", "owner.access")
    assert code == 0 and _statuses(checks, *healthy) == ["pass"] * 4
    assert checks["hosted.agents"]["status"] == "warn"  # nothing has reported yet

    for who, status, hint in (
        ("plain", 403, "not an agent credential"),
        ("stranger", 401, "expired, revoked or wrong"),
        ("outsider", 404, "verify --project-id"),  # a person of another organization
    ):
        code, checks, _ = doctor(who=who)
        assert code == 1, who
        assert _statuses(checks, *healthy) == ["pass", "pass", "pass", "fail"], who
        assert f"(HTTP {status})" in checks["owner.access"]["message"]
        assert hint in checks["owner.access"]["hint"]
        assert checks["hosted.agents"]["status"] == "warn"

    world.project_id = "project_absent"
    code, checks, _ = doctor()
    assert code == 1 and "(HTTP 404)" in checks["owner.access"]["message"]
    assert checks["owner.access"]["hint"] == "verify --project-id"


def test_agents_that_need_attention_are_named(world, doctor, capsys):
    world.report("idle", last_reply=EVIL)
    assert main(world.argv("pause", AGENT, "--reason", "maintenance")) == 0
    capsys.readouterr()
    code, checks, text = doctor()
    assert code == 0 and checks["hosted.agent"]["status"] == "warn"
    assert f"WARN  hosted.agent  {AGENT}: paused\n" in text
    assert "WARN  hosted.agents  1 agent(s) listed; 0 reported" in text
    assert f"tessera agent resume {AGENT}" in checks["hosted.agent"]["hint"]
    assert "forged" not in text  # agent-written text is not repeated


def test_a_stopped_server_fails_and_a_restart_repairs_it(world, doctor):
    world.stop()
    code, checks, text = doctor("--timeout", "5")
    assert code == 1 and "FAIL  control.live  " in text
    assert "--control-url" in checks["control.live"]["hint"]
    assert _statuses(checks, "control.ready", "owner.header", "owner.access") == [
        "warn", "pass", "warn",
    ]  # fmt: skip
    code, checks, _ = doctor("--offline")
    assert code == 0 and checks["control.live"]["message"] == "skipped: --offline"
    world.start()
    code, checks, _ = doctor()
    assert code == 0 and _statuses(checks, "control.live", "owner.access") == ["pass", "pass"]


def test_the_module_runs_as_its_own_process(world):
    def call(*words, **environment):
        argv = world.argv("doctor", *words)[2:]
        return subprocess.run(
            [sys.executable, "-m", "tessera_control.agent_doctor", *argv],
            env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin", **environment},
            capture_output=True,
            text=True,
            timeout=60,
        )

    done = call("--json")
    assert (done.returncode, done.stderr) == (0, "")
    checks = _checks(done.stdout, 0)
    assert _statuses(checks, "control.live", "control.ready", "owner.access") == ["pass"] * 3

    # An API key in the environment is a warning, named but never shown.
    world.stop()
    failed = call(ANTHROPIC_API_KEY=KEY)
    assert (failed.returncode, failed.stderr) == (1, "")
    assert "FAIL  control.live  " in failed.stdout
    assert "WARN  runtime.environment  " in failed.stdout and "ANTHROPIC_API_KEY" in failed.stdout
    assert "synthetic-" not in done.stdout + failed.stdout

    wrong = call("--timeout", "0")
    assert wrong.returncode == 2 and wrong.stdout == "" and "--timeout" in wrong.stderr
    assert "synthetic-" not in wrong.stderr

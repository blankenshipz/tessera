"""The Tier 2 off-platform harness's plan, refusals and cleanup rules. No service is started and
nothing is spent: where ``--run`` is used, the steps themselves are replaced."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("mcp", reason="the off-platform peer needs the mcp extra")

ROOT = Path(__file__).resolve().parents[1]
sys.path.append(str(ROOT / "dev"))

from offplatform_live import live  # noqa: E402
from offplatform_live import run as harness  # noqa: E402

from tessera_agent.agent_supervisor import (  # noqa: E402
    HEARTBEAT_SECONDS,
    AgentProfile,
    ProfileError,
    load_agent,
    load_script,
    scripted_provider,
)

STEPS = [
    "say",
    "run",
    "question",
    "answer",
    "log",
    "stop",
    "approver",
    "supervisor_restart_stale_reported_at",
]


@pytest.fixture(autouse=True)
def no_processes(monkeypatch):
    """Any child process started in this process is a failure."""

    def refuse(*args, **kwargs):
        raise AssertionError("the structure check started a process")

    monkeypatch.setattr(subprocess.Popen, "__init__", refuse)


def plan(capsys, *argv):
    assert harness.main(list(argv)) == 0
    return json.loads(capsys.readouterr().out)


def test_the_default_command_exits_zero_with_the_plan(monkeypatch):
    """The documented command itself, as a script; this one child is the harness's dry run."""
    monkeypatch.undo()
    environment = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG")}
    done = subprocess.run(
        [sys.executable, str(ROOT / "dev/offplatform_live/run.py")],
        capture_output=True,
        text=True,
        timeout=60,
        env=environment,
    )
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert (found["mode"], found["synthetic"], found["processes_started"]) == ("dry-run", True, 0)


def test_the_plan_names_the_topology_and_every_step(capsys):
    found = plan(capsys)
    assert [p["process"] for p in found["topology"]] == [
        "control",
        "supervisor",
        "peer",
        "approver",
    ]
    assert "tessera serve" in found["topology"][0]["command"]
    assert "--agent-talk-tools" in found["topology"][2]["command"]
    assert [s["step"] for s in found["steps"]] == STEPS
    assert (found["spent_cents"], found["spend_ceiling_cents"]) == (0, 0)
    assert found["stale_seconds"] > HEARTBEAT_SECONDS


def test_the_text_plan_names_every_step(capsys):
    assert harness.main(["--format", "text"]) == 0
    shown = capsys.readouterr().out
    assert "synthetic=true" in shown and all(f"step {step}:" in shown for step in STEPS)


def test_owner_peer_and_approver_are_distinct_credentials(capsys):
    credentials = plan(capsys)["credentials"]
    assert harness.PARTIES == ("owner", "peer", "approver")
    kinds = {name: credentials[name]["kind"] for name in harness.PARTIES}
    assert kinds == {"owner": "local_owner", "peer": "human_session", "approver": "agent"}
    # The approver's own start check refuses a credential that can submit.
    assert credentials["approver"]["scopes"] == ["campaign:decide_delegated", "loop:pause"]
    # The supervisor has its own: none of the three parties hosts the agent.
    assert credentials["host"]["kind"] == "agent"
    assert "campaign:decide_delegated" not in credentials["host"]["scopes"]


def test_the_scripted_profile_loads_through_the_supervisors_own_loader(tmp_path):
    harness.write_agent_files(tmp_path / "agents", "project_1")
    trusted = (os.getuid(),)
    profile, policy = load_agent(tmp_path / "agents", harness.AGENT, trusted_uids=trusted)
    assert (profile.provider, profile.live_model) == ("scripted", False)
    assert policy.compute_cents_per_week == 0
    script = load_script(profile, trusted_uids=trusted)
    assert {entry["cost_cents"] for entry in script["responses"]} == {0}
    provider, _ledger = scripted_provider(profile, trusted_uids=trusted)
    assert provider.synthetic is True
    asked = [c["name"] for e in harness.SCRIPT for c in e.get("tool_calls", ())]
    assert sorted(asked) == sorted(profile.tools)


def test_the_scripted_profile_cannot_become_a_live_one(tmp_path):
    document = harness.profile_document("project_1", tmp_path / "script.json")
    with pytest.raises(ProfileError, match="scripted_provider_with_live_model"):
        AgentProfile.from_dict({**document, "live_model": True, "model": {"id": "x"}})


@pytest.mark.parametrize(
    "confirm",
    [
        None,
        "",
        "yes",
        "spend-up-to-0c",
        "spend-up-to--5c",
        "spend-up-to-05c",
        "spend-up-to-1.5c",
        "spend-up-to-fiftyc",
        "spend-up-to-50",
        "spend-up-to-50c ",
        "spend-up-to-50c\n",
        "spend-up-to-٥c",
        "spend-up-to-5001c",
    ],
)
def test_a_genuine_model_is_refused_without_an_exact_confirmation(capsys, confirm):
    argv = ["--genuine-model"] + ([] if confirm is None else [f"--confirm={confirm}"])
    assert harness.main(argv) == 2
    shown = capsys.readouterr()
    assert shown.out == "" and "spend-up-to-<N>c" in shown.err


@pytest.mark.parametrize("cents", [1, 50, 5000])
def test_a_confirmed_genuine_model_is_only_planned(capsys, cents):
    found = plan(capsys, "--genuine-model", "--confirm", f"spend-up-to-{cents}c")
    assert (found["mode"], found["model"], found["synthetic"]) == ("dry-run", "genuine", False)
    assert found["spend_ceiling_cents"] == cents
    assert (found["spent_cents"], found["processes_started"]) == (0, 0)
    assert found["live_run_available"] is False


def test_a_confirmed_genuine_model_run_is_refused(capsys):
    argv = ["--genuine-model", "--confirm", "spend-up-to-50c", "--run"]
    assert harness.main(argv) == 2
    shown = capsys.readouterr()
    assert shown.out == "" and "not implemented" in shown.err


def test_a_confirmation_for_the_scripted_model_is_refused(capsys):
    assert harness.main(["--confirm", "spend-up-to-50c"]) == 2
    assert "only for --genuine-model" in capsys.readouterr().err


# -- the live run's cleanup, with its steps replaced ----------------------------------------------


def replace_steps(monkeypatch, tmp_path, drive, left=()):
    """``--run`` whose steps are ``drive``. Every stop signal arrives again during its cleanup."""

    def close(processes):
        for number in live.STOP_SIGNALS:
            signal.raise_signal(number)
        return list(left)

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(live.Live, "__init__", lambda self, *_: self.__dict__.update(steps=[]))
    monkeypatch.setattr(live.Live, "credentials", {}, raising=False)
    monkeypatch.setattr(live.Live, "drive", drive)
    monkeypatch.setattr(live.Processes, "close", close)


@pytest.mark.parametrize("number", live.STOP_SIGNALS, ids=lambda found: found.name)
@pytest.mark.parametrize(
    ("left", "said"),
    [((), "processes and state were removed"), (("control",), "still running: control")],
)
def test_a_stop_signal_cleans_up_and_says_what_is_left(
    monkeypatch, tmp_path, capsys, number, left, said
):
    replace_steps(monkeypatch, tmp_path, lambda _: signal.raise_signal(number), left)
    # The harness leaves an ignored signal ignored, and pytest may itself run under ``nohup``.
    before = {found: signal.getsignal(found) for found in live.STOP_SIGNALS}
    try:
        for found in live.STOP_SIGNALS:
            signal.signal(found, signal.SIG_DFL)
        assert harness.main(["--run"]) == 130
        assert {signal.getsignal(found) for found in live.STOP_SIGNALS} == {signal.SIG_DFL}
    finally:
        for found, handler in before.items():
            signal.signal(found, handler)
    assert capsys.readouterr().err == f"offplatform_live: interrupted; {said}\n"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("number", live.STOP_SIGNALS, ids=lambda found: found.name)
def test_a_stop_signal_during_a_start_waits_until_the_child_is_recorded(
    monkeypatch, tmp_path, number
):
    processes, child = live.Processes(tmp_path), SimpleNamespace(pid=2**22 + 1)

    def spawn(*args, **kwargs):
        signal.raise_signal(number)  # the child exists, but the harness does not have it yet
        return child

    monkeypatch.setattr(subprocess, "Popen", spawn)
    before = {found: signal.getsignal(found) for found in live.STOP_SIGNALS}
    try:
        signal.signal(number, processes.interrupt)
        with pytest.raises(KeyboardInterrupt):
            processes.start("child", ["true"])
        assert [found for _, found, _ in processes.children] == [child]
    finally:
        for found, handler in before.items():
            signal.signal(found, handler)


def test_an_unexpected_answer_is_a_reported_failure(monkeypatch, tmp_path, capsys):
    replace_steps(monkeypatch, tmp_path, lambda _: "".splitlines()[-1])
    assert harness.main(["--run"]) == 1
    found = json.loads(capsys.readouterr().out)
    assert found["status"] == "failed" and found["error"].startswith("IndexError")
    assert found["cleanup"] == {"processes_left": [], "state_removed": True}


def test_a_run_whose_steps_did_not_all_pass_is_failed(monkeypatch, tmp_path, capsys):
    """No error was raised, but one step is missing from the record."""

    def drive(self):
        for step in STEPS[:-1]:
            self.passed(step)

    replace_steps(monkeypatch, tmp_path, drive)
    assert harness.main(["--run"]) == 1
    found = json.loads(capsys.readouterr().out)
    assert (found["status"], found["error"]) == ("failed", f"steps not passed: {STEPS[-1]}")
    assert [s["status"] for s in found["steps"]] == ["passed"] * (len(STEPS) - 1) + ["not_passed"]
    assert found["spent_cents"] is None  # nothing was read, so nothing is claimed


def logged(monkeypatch, *entries):
    found = object.__new__(live.Live)
    keys = ("run_id", "kind", "cost_cents")
    monkeypatch.setattr(
        live.Live, "log", lambda _: [dict(zip(keys, e, strict=True)) for e in entries]
    )
    return found


def test_the_spend_is_read_from_the_log_of_every_run(monkeypatch):
    free = logged(monkeypatch, ("a", "model_call", 0), ("b", "model_call", 0), ("b", "state", 0))
    free.observe_spend({"a", "b"})
    assert free.spent_cents == 0
    with pytest.raises(live.StepFailed, match=r"no model call.*\['c'\]"):
        free.observe_spend({"a", "b", "c"})
    costly = logged(monkeypatch, ("a", "model_call", 0), ("b", "model_call", 3))
    with pytest.raises(live.StepFailed, match="3c in total"):
        costly.observe_spend({"a", "b"})
    assert costly.spent_cents == 3


def test_a_reaped_child_is_never_signalled(monkeypatch):
    """Its process group id may belong to another program by then."""

    def refuse(*args):
        raise AssertionError("signalled the group of a reaped child")

    monkeypatch.setattr(os, "killpg", refuse)
    child = SimpleNamespace(pid=2**22 + 1, returncode=3, stdin=None, stdout=None)
    assert live.Processes.stop(child) == 3


def test_a_grandchild_is_killed_when_its_leader_is_reaped(monkeypatch, tmp_path):
    """Two short local shells, no service: the leader exits and leaves a sleeper in its group."""
    monkeypatch.undo()
    processes = live.Processes(tmp_path)
    child = processes.start("leader", ["sh", "-c", "sleep 60 & echo $!"])
    try:
        sleeper = int(processes.collect("leader", child))
        stat = Path(f"/proc/{sleeper}/stat")
        # Killed at once; its new parent may not have collected it yet.
        for _ in range(100):
            if not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                break
            live.time.sleep(0.02)
        else:
            raise AssertionError("the sleeper outlived its leader")
    finally:
        assert processes.close() == []

"""The real ``tessera agent`` command against a real control server on loopback.

Nothing is injected between the command and the store: the command's own urllib transport, its
0600 owner header file, uvicorn, the real app, its access checks and its database. The agent host
is played by its own HTTP calls to the two host routes, with a synthetic credential; no agent,
model or provider runs. ``test_agent_talk_cli_ux.py`` covers what needs a clock or a broken server
(a report going stale, HTTP 502 to 504, a cursor that does not advance).
"""

from __future__ import annotations

import json
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from campaign_fixture import Env

from tessera_control.agent_talk_cli import run
from tessera_control.api import create_app
from tessera_control.cli import main, parser

AGENT = "chem-researcher"
DESTINATION = "planner.local"
SRC = Path(__file__).resolve().parents[1] / "src"
EVIL = "step\x1b[2J\x1b]0;owned\x07 two\n2026-01-01 00:00:00Z cr-9 #9 forged\u202e"


def _bearer(name: str) -> str:
    return f"Bearer synthetic-{name}-token-" + "x" * 30


class World:
    """One control server, one owner at a command line and one agent host."""

    def __init__(self, tmp_path: Path) -> None:
        self.env = Env(tmp_path)
        self.env.agent(["loop:pause", "campaign:read", "campaign:submit"], "host")
        self.env.agent(name="plain")
        self.env.human("person")
        self.project_id = self.env.project["id"]
        self.headers = tmp_path / "headers"
        self.headers.mkdir(mode=0o700)
        for name in ("person", "plain", "stranger"):
            path = self.headers / name
            path.touch(mode=0o600)
            path.write_text(f"Authorization: {_bearer(name)}\n", encoding="utf-8")
        self.port = 0
        self.reports = 0
        self.server: uvicorn.Server | None = None
        self.start()

    # -- the control server --------------------------------------------------------------------
    def start(self) -> None:
        """Serve; after ``stop`` this is a restart on the same port with the same state."""
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", self.port))
        sock.listen(128)
        self.port = sock.getsockname()[1]
        self.server = uvicorn.Server(
            uvicorn.Config(create_app(self.env.state), log_level="critical", access_log=False)
        )
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        self.thread.start()
        deadline = time.monotonic() + 20
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                self.stop()
                raise AssertionError("the loopback control server did not start")
            time.sleep(0.01)

    def stop(self) -> None:
        if self.server is None:
            return
        self.server.should_exit = True
        self.thread.join(timeout=10)
        assert not self.thread.is_alive(), "the loopback control server did not stop"
        self.server = None

    # -- the owner -----------------------------------------------------------------------------
    def argv(self, *words: str, who: str = "person") -> list[str]:
        return [
            "agent", *words,
            "--owner-header", str(self.headers / who),
            "--control-url", f"http://127.0.0.1:{self.port}",
            "--project-id", self.project_id,
        ]  # fmt: skip

    # -- the agent host ------------------------------------------------------------------------
    def _host(self, method: str, path: str, body: dict | None = None) -> dict:
        self.reports += 1
        response = httpx.request(
            method,
            f"http://127.0.0.1:{self.port}/projects/{self.project_id}{path}",
            headers={
                "Authorization": _bearer("host"),
                "X-Agent-Destination": DESTINATION,
                "Idempotency-Key": f"host-{self.reports}",
            },
            json=body,
            trust_env=False,
            timeout=30,
        )
        assert response.status_code in (200, 201), response.text
        return response.json()

    def report(self, state: str = "idle", log=(), **status) -> None:
        status = {"state": state, "inbox_cursor": 0, "open_runs": [], **status}
        self._host("POST", f"/agents/{AGENT}/reports", {"status": status, "log": list(log)})

    def ask(self, run_id: str, question_id: str, question: str) -> None:
        body = {"question_id": question_id, "question": question}
        self._host("POST", f"/agent-runs/{run_id}/questions", body)

    def inbox(self) -> dict:
        return self._host("GET", f"/agents/{AGENT}/inbox")


@pytest.fixture
def world(tmp_path, monkeypatch):
    for name in (
        "TESSERA_AUTOMATION_LABEL",
        "TESSERA_DELEGATION_REF",
        "TESSERA_CLI_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    found = World(tmp_path)
    yield found
    found.stop()


@pytest.fixture
def tessera(world, capsys):
    """``tessera agent WORDS`` as the installed command runs it: exit code, stdout, stderr."""

    def call(*words, who="person"):
        code = main(world.argv(*words, who=who))
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return call


def _entries(first: int, last: int, run_id: str = "cr-1") -> list[dict]:
    return [
        {"run_id": run_id, "seq": n, "at": 0, "kind": "tool_call", "line": f"step {n}"}
        for n in range(first, last + 1)
    ]


def _steps(out: str) -> list[int]:
    return [int(line.rsplit(" ", 1)[1]) for line in out.splitlines()]


def _next(out: str) -> str:
    found = [line for line in out.splitlines() if line.startswith("  next: ")]
    assert len(found) == 1, out
    return found[0]


def _error(err: str) -> dict:
    assert "synthetic-" not in err and "Traceback" not in err
    return json.loads(err)


def test_owner_answers_a_question_found_in_the_status(world, tessera):
    question = {"run_id": "cr-1", "question_id": "q-1", "question": "Use 3 seeds?"}
    world.report(
        "waiting_owner",
        current_run="cr-1",
        open_runs=["cr-1"],
        waiting_questions=[question],
        model_cents_today=12.5,
        open_proposals=1,
        pending_wake=["schedule"],
    )
    world.ask(**question)

    code, status, err = tessera("status", AGENT)
    assert (code, err) == (0, "")
    assert status.startswith(f"{AGENT}: waiting_owner\n")
    assert "  current run: cr-1\n" in status
    assert "spend today: model 12.5c, compute n/a" in status
    assert "  waiting: run cr-1 question q-1: Use 3 seeds?\n" in status
    assert "  pending wake: schedule\n" in status
    assert re.search(r"  reported at: \S+ \((\d+m )?\d+s ago\)\n", status), status

    code, listed, _ = tessera("list")
    assert code == 0 and listed.startswith(f"{AGENT}: waiting_owner\n")
    assert "Use 3 seeds?" in listed and "s ago)" in listed
    # ``list`` answers with the summary only: host details are in ``status``.
    assert "pending wake" not in listed

    code, said, _ = tessera("say", AGENT, "Prefer the smaller dataset.")
    assert code == 0 and json.loads(said)["agent"] == AGENT
    assert "messages not yet read: 1" in tessera("status", AGENT)[1]

    code, asked, _ = tessera("questions")
    assert code == 0
    assert [(q["run_id"], q["question"]) for q in json.loads(asked)["questions"]] == [
        ("cr-1", "Use 3 seeds?")
    ]

    # The suggested command works as printed, with the answer in place of TEXT.
    hint = _next(status)
    assert hint == _next(listed)
    words = shlex.split(hint.partition("tessera agent ")[2])
    assert words == ["answer", "cr-1", "q-1", "TEXT"]
    code, answered, err = tessera(*words[:-1], "Yes, three.")
    assert (code, err) == (0, "") and json.loads(answered)["run_id"] == "cr-1"
    assert json.loads(tessera("questions")[1])["questions"] == []

    # Both reached the host, as data.
    inbox = world.inbox()
    assert [m["text"] for m in inbox["messages"]] == ["Prefer the smaller dataset."]
    assert [(a["run_id"], a["answer"]) for a in inbox["answers"]] == [("cr-1", "Yes, three.")]
    world.report("idle", inbox_cursor=inbox["head"])
    after = tessera("status", AGENT)[1]
    assert "messages not yet read: 0" in after and "next:" not in after

    code, _, err = tessera(*words[:-1], "No, five.")
    assert code == 1 and _error(err)["status"] == 409
    assert "state conflict" in _error(err)["hint"]


def test_log_reads_every_page_and_tail_keeps_the_newest(world, tessera):
    # The server ends a page at the report that reaches 200 entries: 300, then 150.
    for first in (1, 151, 301):
        world.report(log=_entries(first, first + 149))
    world.report(log=_entries(1, 2, run_id="cr-2"))

    code, out, err = tessera("log", AGENT, "--run", "cr-1")
    assert (code, err) == (0, "") and _steps(out) == list(range(1, 451))
    assert out.startswith("1970-01-01 00:00:00Z cr-1 #1 step 1\n")
    code, out, _ = tessera("log", AGENT, "--run", "cr-1", "--tail", "3")
    assert code == 0 and _steps(out) == [448, 449, 450]
    code, out, _ = tessera("log", AGENT, "--tail", "3", "--json")
    assert code == 0
    assert [(e["run_id"], e["seq"]) for e in map(json.loads, out.splitlines())] == [
        ("cr-1", 450), ("cr-2", 1), ("cr-2", 2),
    ]  # fmt: skip


def test_reported_escape_sequences_never_reach_the_terminal(world, tessera):
    entry = {**_entries(1, 1)[0], "line": EVIL}
    world.report(log=[entry], last_reply=EVIL, actions=[EVIL])
    clean = "step two 2026-01-01 00:00:00Z cr-9 #9 forged"

    code, out, _ = tessera("log", AGENT)
    assert code == 0 and out == f"1970-01-01 00:00:00Z cr-1 #1 {clean}\n"
    out = tessera("status", AGENT)[1]
    assert f"  last reply: {clean}\n" in out and f"    - {clean}\n" in out
    assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u202e]", out)
    # --json keeps the text as reported; JSON escapes it.
    out = tessera("log", AGENT, "--json")[1]
    assert "\x1b" not in out and "\u202e" not in out
    assert json.loads(out)["line"] == EVIL


def test_pause_and_resume_show_in_the_status(world, tessera):
    world.report("running", current_run="cr-1", open_runs=["cr-1"])
    assert tessera("pause", AGENT, "--reason", "maintenance")[0] == 0
    out = tessera("status", AGENT)[1]
    assert out.startswith(f"{AGENT}: running [paused]\n  paused: pause requested;")
    assert _next(out) == f"  next: lift the pause when ready: tessera agent resume {AGENT}"
    assert world.inbox()["paused"] is True

    world.report("paused")
    out = tessera("status", AGENT)[1]
    assert out.startswith(f"{AGENT}: paused [paused]\n") and "pause requested" not in out
    assert tessera("resume", AGENT)[0] == 0
    world.report("idle")
    assert tessera("status", AGENT)[1].startswith(f"{AGENT}: idle\n")


def test_refusals_and_outages_say_what_to_do(world, tessera):
    assert tessera("list") == (0, "no agents\n", "")
    code, out, err = tessera("status", "nobody")
    assert (code, out) == (1, "") and _error(err)["status"] == 404
    assert "tessera agent list" in _error(err)["hint"]
    # The log route does not say that a name is unknown: it answers with no entries.
    assert tessera("log", "nobody") == (0, "", "")

    code, _, err = tessera("status", "Not Valid")
    assert code == 1 and _error(err)["status"] == 422
    assert "invalid request parameters" in _error(err)["hint"]
    code, _, err = tessera("list", who="stranger")
    assert code == 1 and _error(err)["status"] == 401
    assert "--owner-header" in _error(err)["hint"]
    # A write is refused for its automation label before the route is looked at.
    for words, refusal in (
        (("list",), "owner_route_denied"),
        (("log", AGENT, "--follow"), "owner_route_denied"),
        (("say", AGENT, "hi"), "automation_label_not_owner"),
    ):
        code, out, err = tessera(*words, who="plain")
        assert (code, out) == (1, "") and _error(err)["status"] == 403, words
        assert _error(err)["body"]["code"] == refusal
        assert "not an agent credential" in _error(err)["hint"]

    (world.headers / "person").chmod(0o644)
    code, _, err = tessera("list")
    assert code == 1 and "private regular file" in _error(err)["error"]
    (world.headers / "person").chmod(0o600)

    world.stop()
    for words in (("status", AGENT), ("say", AGENT, "hi")):
        code, out, err = tessera(*words)
        assert (code, out) == (1, "")
        assert _error(err)["kind"] == "refused" and "--control-url" in _error(err)["hint"]


def _follow(world, sleep):
    printed: list[str] = []
    arguments = parser().parse_args(world.argv("log", AGENT, "--follow", "--tail", "1"))
    return run(arguments, out=printed.append, sleep=sleep), printed


def test_follow_survives_a_control_restart(world, capsys):
    """Only the waiting is replaced, so each wait is where the world moves on."""
    world.report(log=_entries(1, 2))

    def restart():
        world.start()
        world.report(log=_entries(3, 4))

    def interrupt():
        raise KeyboardInterrupt

    waits = iter([world.stop, lambda: None, restart, interrupt])
    code, printed = _follow(world, lambda seconds: next(waits)())
    assert code == 130 and _steps("\n".join(printed)) == [2, 3, 4]
    err = capsys.readouterr().err
    assert "(refused); retry 1/5" in err and "retry 2/5" in err and "retry 3/5" not in err


def test_follow_gives_up_when_control_stays_down(world, capsys):
    world.report(log=_entries(1, 1))
    waits: list[float] = []

    def sleep(seconds):
        waits.append(seconds)
        world.stop()

    code, printed = _follow(world, sleep)
    assert code == 1 and _steps("\n".join(printed)) == [1]
    assert len(waits) == 1 + 5
    *retries, last = capsys.readouterr().err.splitlines()
    assert len(retries) == 5 and _error(last)["kind"] == "refused"
    assert "--control-url" in _error(last)["hint"]


def test_follow_through_a_pipe_prints_at_once_and_ends_130_on_ctrl_c(world):
    """A separate process: real waits, a real SIGINT and a pipe instead of a terminal."""
    world.report(log=_entries(1, 1))
    process = subprocess.Popen(
        [sys.executable, "-m", "tessera_control.cli",
         *world.argv("log", AGENT, "--follow", "--poll-seconds", "0.05")],
        env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )  # fmt: skip
    watchdog = threading.Timer(20, process.kill)
    watchdog.start()
    try:
        assert process.stdout.readline().endswith(" cr-1 #1 step 1\n")
        world.report(log=_entries(2, 2))
        assert process.stdout.readline().endswith(" cr-1 #2 step 2\n")
        process.send_signal(signal.SIGINT)
        out, err = process.communicate()
        assert (process.returncode, out, err) == (130, "", "")
    finally:
        watchdog.cancel()
        process.kill()
        process.communicate()

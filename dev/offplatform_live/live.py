"""The processes behind ``run.py --run``: real services on loopback, a scripted model, no spend.

Everything lives in one private temporary directory that is removed at the end, together with
every process started here. Tokens are written only to owner-only files in it and never printed.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from offplatform_live.run import (
    AGENT,
    CREDENTIALS,
    MODEL_NOTE,
    PARTIES,
    SRC,
    STEPS,
    TALK_TOOLS_USED,
    Refused,
    serve_argv,
    supervisor_argv,
    write_agent_files,
    write_private,
)

WAIT_SECONDS = 60.0
# Ctrl-C, ``kill``, and a closed terminal. Each child has its own session, so none reaches it.
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
PROTOCOL = "2025-11-25"
MANIFEST = "platform-agent-manifest.json"
PEER_DESTINATION = "offplatform-peer.local"


class StepFailed(Exception):
    """A live step did not show what it had to show."""


def root_owned_prefix() -> list[str]:
    """The supervisor and the approver read only files owned by root. A user namespace that maps
    this user to root satisfies that rule unchanged, without privileges on the host."""
    if os.getuid() == 0:
        return []
    tool = shutil.which("unshare")
    prefix = [tool or "unshare", "--map-root-user", "--"]
    if tool is None or subprocess.run([*prefix, "true"], capture_output=True).returncode != 0:
        raise Refused(
            "--run needs root, or unprivileged user namespaces (unshare --map-root-user): the "
            "agent supervisor reads only root-owned profiles"
        )
    return prefix


def moment(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class Processes:
    """Every child, each in its own process group, with its stderr in a private file."""

    def __init__(self, root: Path) -> None:
        self.root, self.children = root, []
        self.starting = self.interrupted = False
        # An allowlist: no API key, token or proxy setting of the caller reaches a child.
        self.environment = {
            name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL") if name in os.environ
        } | {
            "PYTHONPATH": str(SRC),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(root),
            "TMPDIR": str(root),
        }

    def interrupt(self, *_: Any) -> None:
        """The handler of the stop signals. The first one ends the run; the ones after it must not
        cut the cleanup short. One that arrives while a child starts waits until it is recorded."""
        if self.starting:
            self.interrupted = True
            return
        _ignore_stop_signals()
        raise KeyboardInterrupt

    def start(self, name: str, argv: list[str], *, pipes: bool = False, **environment: str):
        log = self.root / f"{name}-{len(self.children)}.log"
        # Held by a flag, not by a signal mask: the child would inherit a mask and ignore SIGTERM.
        self.starting = True
        try:
            with open(log, "xb", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
                child = subprocess.Popen(
                    argv,
                    env=self.environment | environment,
                    cwd=self.root,
                    stdin=subprocess.PIPE if pipes else subprocess.DEVNULL,
                    stdout=subprocess.PIPE if pipes else stream,
                    stderr=stream,
                    start_new_session=True,
                )
            self.children.append((name, child, log))
        finally:
            self.starting = False
            if self.interrupted:
                self.interrupt()
        return child

    def finish(self, name: str, argv: list[str], **environment: str) -> str:
        """Run a short command to its end; its output, or a failure."""
        return self.collect(name, self.start(name, argv, **environment))

    def collect(self, name: str, child: subprocess.Popen) -> str:
        try:
            code = self.reap(child, WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            raise StepFailed(f"{name} did not finish in {WAIT_SECONDS:g}s") from None
        output = self.log_of(child).read_text(errors="replace")
        if code != 0:
            raise StepFailed(f"{name} exited {code}: {output[-400:]}")
        return output

    def log_of(self, child: subprocess.Popen) -> Path:
        return next(path for _, found, path in self.children if found is child)

    def check_alive(self, name: str, child: subprocess.Popen) -> None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.reap(child, 0)
            tail = self.log_of(child).read_text(errors="replace")[-400:]
            raise StepFailed(f"{name} exited {child.returncode}: {tail}")

    @staticmethod
    def reap(child: subprocess.Popen, seconds: float) -> int:
        """The child's exit code, once it has ended; ``TimeoutExpired`` if it has not. Whatever
        it left in its group is killed first, while the unreaped leader still holds the group's
        id. After that the id may belong to a stranger, so a reaped child is never signalled."""
        deadline = time.monotonic() + seconds
        while child.returncode is None:
            if os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                return child.wait()
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(child.args, seconds)
            time.sleep(0.02)
        return child.returncode

    @classmethod
    def stop(cls, child: subprocess.Popen, seconds: float = 20.0) -> int:
        """SIGTERM, then SIGKILL, to the child's whole group, unless it was already reaped."""
        for sent, patience in ((signal.SIGTERM, seconds), (signal.SIGKILL, 10.0)):
            if child.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, sent)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    cls.reap(child, patience)
        for pipe in (child.stdin, child.stdout):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
        return cls.reap(child, 10)

    def close(self) -> list[str]:
        """Stop everything, newest first; the names of any process that could not be stopped."""
        left = []
        for name, child, _ in reversed(self.children):
            try:
                self.stop(child)
            except Exception:  # noqa: BLE001 - the others are still stopped
                left.append(name)
        return left


class Peer:
    """A minimal MCP client: JSON-RPC lines over one ``tessera-mcp`` process's stdio."""

    def __init__(
        self, processes: Processes, name: str, token_file: Path, url: str, project: str, dest: str
    ) -> None:
        self.child = processes.start(
            name,
            [sys.executable, "-m", "tessera_mcp.server", "--agent-talk-tools"],
            pipes=True,
            TESSERA_CONTROL_URL=url,
            TESSERA_AGENT_TOKEN_FILE=str(token_file),
            TESSERA_PROJECT_ID=project,
            TESSERA_AGENT_DESTINATION=dest,
        )
        self.lines: queue.Queue[bytes | None] = queue.Queue()
        self.sequence = 0
        threading.Thread(target=self._read, daemon=True).start()
        self.server = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "offplatform-live", "version": "1"},
            },
        )
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            for line in self.child.stdout:
                self.lines.put(line)
        self.lines.put(None)

    def _send(self, message: dict[str, Any]) -> None:
        try:
            self.child.stdin.write(json.dumps(message).encode() + b"\n")
            self.child.stdin.flush()
        except OSError:
            raise StepFailed("tessera-mcp closed its input") from None

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.sequence += 1
        self._send({"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params})
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            try:
                line = self.lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise StepFailed(f"tessera-mcp did not answer {method}") from None
            if line is None:
                raise StepFailed("tessera-mcp exited")
            answer = json.loads(line)
            if answer.get("id") != self.sequence:
                continue  # a notification
            if "error" in answer:
                raise StepFailed(f"{method} failed: {str(answer['error'])[:300]}")
            return answer["result"]

    def raw_call(self, tool: str, **arguments: Any) -> tuple[bool, str]:
        """Whether the tool call succeeded, and its text."""
        result = self.request("tools/call", {"name": tool, "arguments": arguments})
        text = "".join(c.get("text", "") for c in result.get("content", ()))
        return not result.get("isError", False), text

    def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        ok, text = self.raw_call(tool, **arguments)
        if not ok:
            raise StepFailed(f"{tool} was refused: {text[:300]}")
        return json.loads(text)


class Live:
    spent_cents: int | None = None  # what the agent's log shows; unknown until it was read

    def __init__(self, root: Path, processes: Processes, stale_seconds: int) -> None:
        self.root, self.processes, self.stale_seconds = root, processes, stale_seconds
        self.steps: list[dict[str, Any]] = []
        self.credentials: dict[str, dict[str, Any]] = {}
        self.prefix = root_owned_prefix()
        self.opener = build_opener(ProxyHandler({}))
        self.sequence = 0
        self.supervisor: subprocess.Popen | None = None

    # -- control ----------------------------------------------------------------------------
    def http(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """One request with the root owner's credential."""
        self.sequence += 1
        request = Request(
            self.url + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={
                "Authorization": "Bearer " + self.owner_token,
                "Content-Type": "application/json",
                "Idempotency-Key": f"offplatform-{self.sequence}",
            },
        )
        try:
            with self.opener.open(request, timeout=30) as response:
                return json.loads(response.read())
        except HTTPError as error:
            detail = error.read(400).decode(errors="replace")
            raise StepFailed(f"{method} {path} answered {error.code}: {detail}") from None

    def wait(self, what: str, probe: Callable[[], Any], child: subprocess.Popen | None = None):
        """Poll until ``probe`` returns something true; ``child`` must stay alive meanwhile."""
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            if child is not None:
                self.processes.check_alive(what, child)
            found = probe()
            if found:
                return found
            time.sleep(0.3)
        raise StepFailed(f"timed out waiting for {what}")

    def start_control(self) -> None:
        state = self.root / "control"
        cli = [sys.executable, "-m", "tessera_control.cli"]
        # Independent of the control state, so it overlaps the control service's own start.
        self.manifest = self.processes.start(
            "manifest",
            [*cli, "mcp", "manifest", "--agent-view", "--out", str(self.root / MANIFEST)],
        )
        self.processes.finish("control-init", [*cli, "init", "--state-dir", str(state)])
        header = (state / "owner.header").read_text()
        self.owner_token = header.strip().removeprefix("Authorization: Bearer ")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        child = self.processes.start("control", [*cli, *serve_argv(state, self.port)])

        def ready() -> bool:
            try:
                with self.opener.open(self.url + "/health/ready", timeout=5) as response:
                    return response.status == 200
            except OSError:
                return False

        self.wait("control", ready, child)

    # -- credentials and files ----------------------------------------------------------------
    def issue(self, name: str, destination: str) -> Path:
        """Issue one credential as the root owner; its token goes to a private file only."""
        declared, token = CREDENTIALS[name], secrets.token_urlsafe(32)
        body: dict[str, Any] = {
            "token": token,
            "kind": declared["kind"],
            "audience": "control",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
        if declared["kind"] == "agent":
            body["project_id"] = self.project
            body["external_agent"] = {"actions": declared["scopes"], "destination": destination}
        answer = self.http("POST", "/credentials", body)
        self.credentials[name] = {
            "principal_id": answer["principal_id"],
            "kind": answer["kind"],
            "role": answer["role"],
            "scopes": declared["scopes"],
        }
        directory = self.root / f"{name}-credential"
        directory.mkdir(mode=0o700)
        return write_private(directory / f"{'agent' if name == 'host' else name}-token", token)

    def provision(self) -> None:
        me = self.http("GET", "/me")
        self.credentials["owner"] = {
            "principal_id": me["principal_id"],
            "kind": me["kind"],
            "role": me["role"],
            "scopes": [],
        }
        self.project = self.http("POST", "/projects", {"name": "off-platform synthetic"})["id"]
        self.peer_token = self.issue("peer", PEER_DESTINATION)
        self.approver_token = self.issue("approver", "approver.local")
        self.host_token = self.issue("host", "agent-host.local")
        principals = {found["principal_id"] for found in self.credentials.values()}
        if len(principals) != len(CREDENTIALS):
            raise StepFailed("the credentials do not have distinct principals")
        write_agent_files(self.root / "agents", self.project)
        self.processes.collect("manifest", self.manifest)
        (self.root / MANIFEST).rename(self.root / "agents" / MANIFEST)
        # The name belongs to the host's principal before it first reports.
        self.http(
            "POST",
            f"/projects/{self.project}/agents/{AGENT}/host",
            {
                "host_principal_id": self.credentials["host"]["principal_id"],
                "reason": "off-platform harness",
            },
        )

    def start_supervisor(self) -> None:
        self.supervisor = self.processes.start(
            "supervisor",
            [*self.prefix, sys.executable, "-m", "tessera_agent.agent_supervisor"]
            + supervisor_argv(self.root, self.port),
            CREDENTIALS_DIRECTORY=str(self.host_token.parent),
        )

    # -- what the peer sees -------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        return self.peer.call("tessera_agent_status", agent=AGENT)

    def log(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        after = 0
        while True:
            page = self.peer.call("tessera_agent_log", agent=AGENT, after=after)
            entries += page["entries"]
            if page["next_after"] == after:
                return entries
            after = page["next_after"]

    def question(self, exclude: set[str]) -> dict[str, Any]:
        """The open question of a run not in ``exclude``, once the host reports it waiting."""

        def probe() -> dict[str, Any] | None:
            if self.status()["state"] != "waiting_owner":
                return None
            asked = self.peer.call("tessera_agent_questions")["questions"]
            return next((q for q in asked if q["run_id"] not in exclude), None)

        return self.wait("supervisor", probe, self.supervisor)

    def ended(self, run_id: str) -> dict[str, Any]:
        """The host's report that ``run_id`` closed."""

        def probe() -> dict[str, Any] | None:
            seen = self.status()
            last = (seen["status"] or {}).get("last_run_outcome") or {}
            return seen if last.get("run_id") == run_id and seen["state"] == "idle" else None

        return self.wait("supervisor", probe, self.supervisor)

    def answer(self, question: dict[str, Any]) -> dict[str, Any]:
        self.peer.call(
            "tessera_agent_answer",
            run_id=question["run_id"],
            question_id=question["question_id"],
            answer="small",
        )
        seen = self.ended(question["run_id"])
        if seen["status"]["last_run_outcome"]["state"] != "completed":
            raise StepFailed(f"the run ended {seen['status']['last_run_outcome']}")
        return seen

    def passed(self, step: str, **evidence: Any) -> None:
        self.steps.append({"step": step, "status": "passed", "evidence": evidence})

    # -- the steps ----------------------------------------------------------------------------
    def drive(self) -> None:
        self.start_control()
        self.provision()
        self.peer = Peer(
            self.processes, "peer", self.peer_token, self.url, self.project, PEER_DESTINATION
        )
        offered = {t["name"] for t in self.peer.request("tools/list", {})["tools"]}
        if not set(TALK_TOOLS_USED) <= offered:
            raise StepFailed("tessera-mcp does not offer the talk tools")

        # A message waiting before the first start is the first wake (else the schedule is).
        said = self.peer.call("tessera_agent_say", agent=AGENT, text="Start (synthetic).")
        self.passed("say", event=said["event"], message_id=said["message_id"])
        self.start_supervisor()
        first = self.question(set())
        run = first["run_id"]
        listed = [e for e in self.log() if e["run_id"] == run and e["kind"] == "tool_call"]
        if not any(e["tool"] == "tessera_list_campaigns" and not e["code"] for e in listed):
            raise StepFailed("the run did not make its scripted platform read")
        self.passed("run", run_id=run, tools=[e["tool"] for e in listed])
        self.passed("question", question_id=first["question_id"], question=first["question"])
        seen = self.answer(first)
        self.passed("answer", run_state="completed", last_reply=seen["last_reply"])
        entries = [e for e in self.log() if e["run_id"] == run]
        if not any(e["kind"] == "state" for e in entries):
            raise StepFailed("the log lacks the run's states")
        if any(e["cost_cents"] for e in entries):
            raise StepFailed("the log shows a cost for the scripted run")
        self.passed("log", entries=len(entries), kinds=sorted({e["kind"] for e in entries}))

        self.peer.call("tessera_agent_say", agent=AGENT, text="Again (synthetic).")
        second = self.question({run})["run_id"]
        asked = self.peer.call("tessera_agent_stop", agent=AGENT, reason="harness stop step")
        outcome = self.ended(second)["status"]["last_run_outcome"]
        if second not in asked["runs_stop_requested"]:
            raise StepFailed(f"stop did not name the second run: {asked['runs_stop_requested']}")
        if outcome["state"] != "stopped":
            raise StepFailed(f"the stopped run ended {outcome}")
        self.passed("stop", run_id=second, run_state=outcome["state"])

        third = self.restart({run, second})
        self.observe_spend({run, second, third})

    def observe_spend(self, runs: set[str]) -> None:
        """The cost of every entry in the agent's log, which must cover each run's model calls."""
        entries = self.log()
        unseen = runs - {e["run_id"] for e in entries if e["kind"] == "model_call"}
        if unseen:
            raise StepFailed(f"the log shows no model call, so no cost, for {sorted(unseen)}")
        self.spent_cents = sum(e["cost_cents"] for e in entries)
        if any(e["cost_cents"] for e in entries):
            raise StepFailed(f"the scripted runs show a cost: {self.spent_cents}c in total")

    def approver(self) -> None:
        """The approver's real entry point under a signed delegation. No campaign exists, so it
        has nothing to approve; Tier 1 covers the decisions."""
        delegation = self.http(
            "POST",
            f"/projects/{self.project}/approval-delegations",
            {
                "terms": {
                    "budget_ceiling_cents": 1,
                    "per_run_cap_cents": 1,
                    "allowed_providers": ["local-docker"],
                },
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            },
        )["id"]
        config = write_private(
            self.approver_token.parent / "approver.json",
            {"version": 1, "project_id": self.project, "delegation_ids": [delegation]},
        )
        results = {}
        for mode in ("check", "once"):
            output = self.processes.finish(
                f"approver-{mode}",
                [*self.prefix, sys.executable, "-m", "tessera_agent.delegated_approver", mode]
                + ["--state-dir", str(self.root / "approver-state"), "--config", str(config)]
                + ["--control-url", self.url, "--destination", "approver.local"]
                + ["--token-file", str(self.approver_token)],
            )
            results[mode] = json.loads(output.splitlines()[-1])
        denied = Peer(
            self.processes,
            "approver-talk",
            self.approver_token,
            self.url,
            self.project,
            "approver.local",
        )
        ok, text = denied.raw_call("tessera_agent_say", agent=AGENT, text="must be refused")
        self.processes.stop(denied.child)
        if ok:
            raise StepFailed("an agent credential was allowed to use the talk tools")
        # Only the peer's own message, sent while the supervisor is down, may be waiting.
        waiting = self.status()["messages_not_yet_read"]
        if waiting != 1:
            raise StepFailed(
                f"{waiting} messages wait for the stopped supervisor, not only the peer's one"
            )
        self.passed("approver", **results, talk_tools_refused=True, refusal=text[:200])

    def restart(self, earlier: set[str]) -> str:
        """Stop the supervisor, watch, start it again; the run that the waiting message woke."""
        from tessera_agent.agent_supervisor import HEARTBEAT_SECONDS

        code = self.processes.stop(self.supervisor)
        if code != 0:
            raise StepFailed(f"the supervisor exited {code} on SIGTERM")
        stale = self.status()["reported_at"]
        self.peer.call("tessera_agent_say", agent=AGENT, text="While down (synthetic).")
        began = time.monotonic()
        self.approver()  # independent of the supervisor, so it uses the time it is down
        while True:
            watched = time.monotonic() - began
            seen = self.status()
            if seen["reported_at"] != stale or seen["messages_not_yet_read"] != 1:
                raise StepFailed("reported_at or the inbox moved while the supervisor was down")
            if watched >= self.stale_seconds:
                break
            time.sleep(1)

        self.start_supervisor()

        def advanced(since: str) -> Callable[[], str | None]:
            def probe() -> str | None:
                at = self.status()["reported_at"]
                return at if moment(at) > moment(since) else None

            return probe

        recovered = self.wait("supervisor", advanced(stale), self.supervisor)
        third = self.question(earlier)
        final = self.answer(third)["reported_at"]
        if not moment(final) > moment(recovered):
            raise StepFailed("reported_at did not keep advancing after the restart")
        self.passed(
            "supervisor_restart_stale_reported_at",
            stale_reported_at=stale,
            watched_seconds=round(watched, 1),
            heartbeat_seconds=HEARTBEAT_SECONDS,
            outlasted_heartbeat=watched > HEARTBEAT_SECONDS,
            recovered_reported_at=recovered,
            final_reported_at=final,
            waiting_message_ran=third["run_id"],
        )
        return third["run_id"]


def _ignore_stop_signals() -> None:
    for number in STOP_SIGNALS:
        signal.signal(number, signal.SIG_IGN)


def live_run(*, stale_seconds: int) -> dict[str, Any]:
    """Run every step once and report. All children are stopped before this returns or raises; a
    ``KeyboardInterrupt`` says what the cleanup left."""
    root = Path(tempfile.mkdtemp(prefix="tessera-offplatform-"))
    processes = Processes(root)
    before = {number: signal.getsignal(number) for number in STOP_SIGNALS}
    began, error, live = time.monotonic(), None, None
    left: list[str] = []
    try:
        try:
            for number, handler in before.items():
                if handler is not signal.SIG_IGN:  # ``nohup`` stays in force
                    signal.signal(number, processes.interrupt)
            live = Live(root, processes, stale_seconds)
            live.drive()
        except Refused:
            raise
        except Exception as failure:  # noqa: BLE001 - reported as the run's failure
            error = f"{type(failure).__name__}: {failure}"
        finally:
            try:
                _ignore_stop_signals()
            finally:
                left = processes.close()
                shutil.rmtree(root, ignore_errors=True)
    except KeyboardInterrupt:
        remains = [f"still running: {', '.join(left)}"] if left else []
        remains += [f"state left in {root}"] if root.exists() else []
        raise KeyboardInterrupt("; ".join(remains) or "processes and state were removed") from None
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)
    if left:
        error = f"{error or 'cleanup failed'}; still running: {', '.join(left)}"
    steps = live.steps if live else []
    done = {found["step"] for found in steps if found["status"] == "passed"}
    missing = [name for name, _ in STEPS if name not in done]
    steps += [{"step": name, "status": "not_passed", "evidence": {}} for name in missing]
    if missing and not error:
        error = f"steps not passed: {', '.join(missing)}"
    credentials = live.credentials if live else {}
    return {
        "harness": "offplatform_live",
        "tier": 2,
        "mode": "live-processes",
        "model": "scripted",
        "synthetic": True,
        "note": MODEL_NOTE,
        "spent_cents": live.spent_cents if live else None,
        "status": "failed" if error or missing else "passed",
        "error": error,
        "seconds": round(time.monotonic() - began, 1),
        "parties": list(PARTIES),
        "credentials": credentials,
        "steps": steps,
        "processes_started": [name for name, _, _ in processes.children],
        "cleanup": {"processes_left": left, "state_removed": not root.exists()},
    }

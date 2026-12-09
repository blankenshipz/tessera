"""Shared fakes for the agent loop tests: a tool registry, a stub control plane and a loop
factory. No network, no model provider other than the scripted fake."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from tessera_agent.agent_loop import (
    AgentLoop,
    CombinedSignals,
    ControlToolExecutor,
    FakeProvider,
    LocalSignals,
    RunLimits,
    SyntheticSpendControl,
    loop_tool_manifest,
    mount_loop_tools,
)
from tessera_agent.agent_run_log import RunLog
from tessera_agent.model_spend_client import SpendLedger
from tessera_agent.remote_reasoning_store import ReasoningStore
from tessera_control.tool_registry import ToolRegistry

PROJECT = "p1"
_OBJ = {"type": "object"}


def _entry(name, method, path, permission, **extra):
    mutates = extra.pop("mutates", method != "GET")
    return {
        "name": name,
        "method": method,
        "path": path,
        "permission": permission,
        "loop_callable": extra.pop("loop_callable", True),
        "input_schema": _OBJ,
        "mutates": mutates,
        "idempotent": True,
        "idempotency_key_required": mutates,
        "refusal_codes": ["forbidden", "invalid"],
        **extra,
    }


SERVED = [
    ("GET", "/campaigns/{campaign_id}"),
    ("GET", "/projects/{project_id}/status"),
    ("POST", "/projects/{project_id}/campaigns"),
    ("POST", "/projects/{project_id}/observations"),
    ("POST", "/projects/{project_id}/wipe"),
]


def registry() -> ToolRegistry:
    found = ToolRegistry(SERVED)
    found.register_manifest(
        {
            "manifest_version": 2,
            "module": "test.tools",
            "tools": [
                _entry(
                    "tessera_get_campaign",
                    "GET",
                    "/campaigns/{campaign_id}",
                    "read",
                    as_of_cursor="accepts_and_echoes",
                ),
                _entry("tessera_status", "GET", "/projects/{project_id}/status", "read"),
                _entry(
                    "tessera_submit_campaign",
                    "POST",
                    "/projects/{project_id}/campaigns",
                    "propose",
                    preview_commit=True,
                ),
                _entry(
                    "tessera_record_observation",
                    "POST",
                    "/projects/{project_id}/observations",
                    "propose",
                ),
                _entry(
                    "tessera_wipe",
                    "POST",
                    "/projects/{project_id}/wipe",
                    "owner",
                    loop_callable=False,
                ),
            ],
        }
    )
    found.register_manifest(loop_tool_manifest())
    mount_loop_tools(found)
    return found


class StubControl:
    """The control plane's agent-tool and agent-run routes, in memory. Records every request."""

    def __init__(self, *, cursor_in_header=False, warn=None, refuse_preview=None):
        self.requests: list[tuple[str, str, dict | None, str | None]] = []
        self.headers: list[dict[str, str]] = []  # the extra request headers (run identity)
        self.commits: dict[str, dict] = {}
        self.effects = 0
        self.cursor = 100
        self.cursor_in_header, self.warn = cursor_in_header, warn
        self.refuse_preview = refuse_preview
        self.refuse_commit: list[str] = []
        self.crash_after_commit = False
        self.issued: set[str] = set()
        self.expired: set[str] = set()
        self.signals = {"stop": None, "kill": None, "answers": []}
        self.questions: list[dict] = []

    def request(self, method, path, body, key, headers=None):
        self.requests.append((method, path, body, key))
        self.headers.append(dict(headers or {}))
        parts = path.split("?")[0].strip("/").split("/")
        if parts[:3] == ["projects", PROJECT, "agent-tools"]:
            return self._tool(parts[3], parts[4], body or {}, key)
        if parts[:3] == ["projects", PROJECT, "agent-runs"]:
            if parts[-1] == "signals":
                return 200, {}, {"run_id": parts[3], **self.signals, "head": self.cursor}
            if parts[-1] == "questions":
                self.questions.append(body)
                return 201, {}, {"question_id": body["question_id"]}
        if path == f"/projects/{PROJECT}/status":
            return 200, {}, {"healthy": True, "cost_cents": 0}
        if path == f"/projects/{PROJECT}/observations":
            return 201, {}, {"recorded": body}
        return 404, {}, {"detail": "Not found.", "code": "not_found"}

    def _tool(self, name, phase, body, key):
        self.cursor += 1
        cursor = f"c{self.cursor}"
        headers = {"X-Tessera-Cursor": cursor} if self.cursor_in_header else {}
        echo = {} if self.cursor_in_header else {"as_of_cursor": cursor}
        warn = {"warnings": [{"code": self.warn, "detail": "stub"}]} if self.warn else {}
        if phase == "read":
            return 200, headers, {"output": {"campaign": body["arguments"]}, **echo, **warn}
        if phase == "preview":
            if self.refuse_preview:
                return (
                    200,
                    {},
                    {
                        "preview_digest": None,
                        "effect_summary": "refused",
                        "refusal": {"code": self.refuse_preview, "detail": "Refused by stub."},
                        **echo,
                        "expires_at": None,
                    },
                )
            digest = hashlib.sha256(
                json.dumps([name, body["arguments"], self.effects], sort_keys=True).encode()
            ).hexdigest()
            self.issued.add(digest)
            self.expired.discard(digest)  # a new preview refreshes the expiry, as the server does
            return (
                200,
                headers,
                {
                    "preview_digest": digest,
                    "effect_summary": f"Would submit ({len(body['arguments'])} fields).",
                    "refusal": None,
                    **echo,
                    "expires_at": "2026-11-26T00:15:00Z",
                },
            )
        if phase == "commit":
            # As the server does: a known key replays first, whatever the preview's age.
            if key in self.commits:
                return 200, {}, {**self.commits[key], "replayed": True}
            if body["preview_digest"] in self.expired:
                return 409, {}, {"detail": "That preview expired.", "code": "preview_expired"}
            if self.refuse_commit:
                code = self.refuse_commit.pop(0)
                return 409, {}, {"detail": "Refused by stub.", "code": code}
            self.effects += 1
            answer = {
                "result": {"campaign_id": f"cmp-{self.effects}"},
                "status": 201,
                "preview_digest": body["preview_digest"],
                "replayed": False,
                "cost_cents": 2,
            }
            self.commits[key] = answer
            if self.crash_after_commit:
                self.crash_after_commit = False
                raise SystemExit("crash after commit")
            return 201, {}, answer
        return 404, {}, {"detail": "Not found.", "code": "not_found"}

    def expire_all(self):
        """Every preview issued so far is past its 15 minutes."""
        self.expired |= self.issued

    def paths(self):
        return [(method, path.split("?")[0]) for method, path, _, _ in self.requests]


class Clock:
    def __init__(self, now=1_000_000.0, step=0.0):
        self.now, self.step = now, step

    def __call__(self):
        self.now += self.step
        return self.now


class Harness:
    """One store, registry, stub control and kill marker; builds loops on demand."""

    def __init__(self, tmp_path: Path, **control):
        directory = tmp_path / "state"
        self.store = ReasoningStore(directory)
        self.log = RunLog(self.store)
        self.registry = registry()
        self.control = StubControl(**control)
        self.spend = SyntheticSpendControl()
        self.marker = tmp_path / "kill" / "agent-loop.kill"
        self.marker.parent.mkdir(mode=0o700)
        self.clock = Clock()

    def loop(self, script, subtasks=None, *, control_signals=False, provider=None):
        signals = LocalSignals(self.log, self.marker)
        if control_signals:
            from tessera_agent.agent_loop import ControlSignals

            signals = CombinedSignals(signals, ControlSignals(self.control, PROJECT))
        return AgentLoop(
            store=self.store,
            registry=self.registry,
            provider=provider or FakeProvider(script, subtasks),
            executor=ControlToolExecutor(self.control, PROJECT),
            ledger=SpendLedger(self.spend, PROJECT, "fake", "fake-scripted"),
            signals=signals,
            project_id=PROJECT,
            clock=self.clock,
        )

    def events(self, run_id):
        return self.log.events(run_id)


ALL_TOOLS = [
    "tessera_get_campaign",
    "tessera_status",
    "tessera_submit_campaign",
    "tessera_record_observation",
    "write_note",
    "write_memory",
    "spawn_subtask",
    "ask_owner",
    "stop",
]


def limits(**overrides):
    return RunLimits(**{"max_steps": 8, "budget_cents": 50, **overrides})


def read(campaign="c-1", **extra):
    return {"name": "tessera_get_campaign", "arguments": {"campaign_id": campaign, **extra}}


def submit(name="probe"):
    return {"name": "tessera_submit_campaign", "arguments": {"spec": {"name": name}}}

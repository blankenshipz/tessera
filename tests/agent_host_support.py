"""A hosted agent over an in-memory control plane: the real supervisor, policy, loop, stores and
proposal log; only the control plane's answers and the model's script are fakes."""

from __future__ import annotations

from pathlib import Path

from agent_loop_support import PROJECT, StubControl, registry

from tessera_agent.agent_loop import FakeProvider, SyntheticSpendControl
from tessera_agent.agent_policy import AgentPolicy
from tessera_agent.agent_run_log import RunLog
from tessera_agent.agent_supervisor import AgentProfile, AgentSupervisor, build_hosted_agent
from tessera_agent.model_spend_client import SpendLedger
from tessera_agent.remote_reasoning_store import ReasoningStore

AGENT = "chem-researcher"
CAMPAIGN = "camp-1"
TOOLS = ["tessera_get_campaign", "tessera_status", "ask_owner", "stop"]


def profile(agent=AGENT, **extra) -> AgentProfile:
    return AgentProfile.from_dict(
        {
            "version": 1,
            "agent": agent,
            "project_id": PROJECT,
            "goal": "Study basis sets.",
            "tools": TOOLS,
            "schedule_hours": 168,
            **extra,
        }
    )


class HostControl(StubControl):
    """``StubControl`` plus the host's inbox, reports and campaign views. ``down`` makes every
    request fail as a refused connection does; ``refuse_reports`` answers reports 503."""

    def __init__(self):
        super().__init__()
        self.campaigns: dict[str, dict] = {}
        self.messages: list[dict] = []
        self.reports: list[tuple[str, dict, str]] = []  # accepted: (agent, body, key)
        self.attempts: list[str] = []
        self.down = self.refuse_reports = False

    def request(self, method, path, body, key, headers=None):
        self.attempts.append(f"{method} {path.split('?')[0]}")
        if self.down:
            raise ConnectionRefusedError("refused")
        parts = path.split("?")[0].strip("/").split("/")
        if parts[0] == "campaigns":
            found = self.campaigns.get(parts[1])
            return (200, {}, dict(found)) if found else (404, {}, {"code": "not_found"})
        if parts[-1] == "inbox":
            after = int(path.split("after=")[1])
            new = [m for m in self.messages if m["cursor"] > after]
            head = max([after, *(m["cursor"] for m in new)])
            return 200, {}, {"head": head, "messages": new, "paused": False, "killed": False}
        if parts[-1] == "reports":
            if self.refuse_reports:
                return 503, {}, {"detail": "busy"}
            self.reports.append((parts[3], body, key))
            return 201, {}, {}
        return super().request(method, path, body, key, headers)

    def _tool(self, name, phase, body, key):
        if name == "tessera_get_campaign" and phase == "read":
            found = self.campaigns.get(body["arguments"]["campaign_id"])
            if found is None:
                return 404, {}, {"detail": "Campaign was not found.", "code": "not_found"}
            return 200, {}, {"output": dict(found), "as_of_cursor": f"c{self.cursor}"}
        return super()._tool(name, phase, body, key)

    def tries(self, suffix: str) -> int:
        return sum(1 for a in self.attempts if a.endswith(suffix))


class Scripts:
    """Plays the next queued script for each new run; a resumed run continues its own."""

    synthetic, provider_id, model = True, "fake", "fake-scripted"

    def __init__(self):
        self.queue: list[list[dict]] = []
        self.playing: dict[str, FakeProvider] = {}
        self.goals: list[str] = []
        self.tools: list[str] = []

    def worst_case_cents(self, messages, tools):
        return 1

    def step(self, messages, tools):
        goal = messages[0]["content"]["goal"]
        self.tools = [tool["name"] for tool in tools]
        if goal not in self.playing or not any(m["role"] == "assistant" for m in messages):
            self.playing[goal] = FakeProvider(self.queue.pop(0))
            self.goals.append(goal)
        return self.playing[goal].step(messages, tools)

    def for_child(self, child_run_id, goal):
        raise AssertionError("no subtasks here")


class HostRig:
    """One host process over persistent state; ``pass_time`` moves its clock, ``restart``
    replaces the process. The first scheduled check-in is already behind it."""

    def __init__(self, tmp_path: Path, agents=(AGENT,), **profile_extra):
        self.now = 1_800_000_000.0
        self.store = ReasoningStore(tmp_path / "state")
        self.log = RunLog(self.store)
        self.registry = registry()
        self.control, self.provider = HostControl(), Scripts()
        self.marker = tmp_path / "kill" / "agent-loop.kill"
        self.marker.parent.mkdir(mode=0o700)
        self.printed: list[str] = []
        self.profiles = [profile(agent, **profile_extra) for agent in agents]
        self.restart()
        for _ in agents:
            self.provider.queue.append([{"text": "Checked in."}])
        self.supervisor.tick()

    def restart(self):
        self.hosted = {
            p.agent: build_hosted_agent(
                p,
                AgentPolicy(agent=p.agent, project_id=PROJECT),
                store=self.store,
                registry=self.registry,
                transport=self.control,
                provider=self.provider,
                spend_ledger=SpendLedger(SyntheticSpendControl(), PROJECT, "fake", "fake-scripted"),
                kill_marker=self.marker,
                clock=lambda: self.now,
                memory=lambda: (None, None),
            )
            for p in self.profiles
        }
        self.supervisor = AgentSupervisor(
            self.store, self.hosted.values(), clock=lambda: self.now, out=self.printed.append
        )

    @property
    def book(self):
        return self.supervisor.book

    @property
    def loop(self):
        return self.hosted[AGENT].loop

    def tick(self, seconds: float = 15.0, agent=AGENT) -> str:
        self.now += seconds
        return self.supervisor.tick()[agent]

    def campaign(self, campaign_id=CAMPAIGN, status="submitted", agent=AGENT, **view) -> str:
        """A campaign the agent submitted: its proposal, and the control plane's view."""
        self.control.campaigns[campaign_id] = {"id": campaign_id, "status": status, **view}
        log = self.hosted[agent].budget.proposals
        common = {"agent": agent, "project_id": PROJECT, "run_id": "r0", "now": self.now}
        request = {"spec": {"name": campaign_id, "budget_cap_cents": 10}}
        pid = log.record(state="proposed", request=request, **common)["proposal_id"]
        log.record(state="submitted", pid=pid, campaign_id=campaign_id, **common)
        return pid

    def moves(self, status, campaign_id=CAMPAIGN, **view):
        self.control.campaigns[campaign_id].update(status=status, **view)

    def say(self, text="Go."):
        cursor = len(self.control.messages) + 1
        self.control.messages.append(
            {"message_id": f"msg-{cursor}", "cursor": cursor, "text": text}
        )

    def plays(self, *script):
        self.provider.queue.append(list(script))

    def runs(self, agent=AGENT) -> list[str]:
        return [w["run_id"] for w in self.book.started(agent)]

    def last_wake(self, agent=AGENT) -> dict:
        return self.book.started(agent)[-1]

    def status(self) -> dict:
        return self.control.reports[-1][1]["status"]


def wait(call_id="w", campaign_id=CAMPAIGN, **arguments) -> dict:
    arguments = {"campaign_id": campaign_id, **arguments}
    return {"tool_calls": [{"id": call_id, "name": "wait_for_campaign", "arguments": arguments}]}

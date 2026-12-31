"""Agents beside each other: each in its own worker thread under one control thread, with caps that
hold when runs work at the same time, and with the read-only module tools a profile may name.
Scripted models, local stores and an in-memory control plane."""

from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
from pathlib import Path

import pytest
from agent_host_support import HostControl, profile
from agent_loop_support import PROJECT, registry

from tessera_agent import agent_supervisor
from tessera_agent.agent_loop import (
    FakeProvider,
    SyntheticSpendControl,
    ToolOutcome,
)
from tessera_agent.agent_policy import (
    AGENT_CAP_COMPUTE_DAY,
    AGENT_CAP_MODEL_DAY,
    REVIEW_SUBMIT_TOOL,
    AgentBudget,
    AgentPolicy,
    AgentSpendLedger,
    PolicyToolExecutor,
)
from tessera_agent.agent_run_log import RunLog
from tessera_agent.agent_supervisor import (
    QUARANTINE_AFTER,
    AgentSupervisor,
    HostChannel,
    ProfileError,
    RefusedAgent,
    ToolsetRefused,
    build_hosted_agent,
    check_toolset,
    load_module_manifests,
    registry_from_manifest,
)
from tessera_agent.model_spend_client import SpendLedger
from tessera_agent.remote_reasoning_store import ReasoningStore
from tessera_control.tool_registry import RunToolset, ToolRefused

ONE, TWO = "a-one", "b-two"
DONE = {"text": "Noted."}
ASKING = {"tool_calls": [{"name": "ask_owner", "arguments": {"question": "Which one?"}}]}
READING = {"tool_calls": [{"name": "tessera_status", "arguments": {}}]}
WITHIN = 10.0
ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs" / "agent-tools" / "trading-evidence-manifest.json"
UID = os.getuid()


def eventually(check, what="the host"):
    ends = time.monotonic() + WITHIN
    while time.monotonic() < ends:
        found = check()
        if found:
            return found
        time.sleep(0.01)
    raise AssertionError(f"{what} did not get there")


class Control(HostControl):
    """``HostControl`` with an inbox, a pause and stops for each agent."""

    def __init__(self):
        super().__init__()
        self.lock = threading.RLock()
        self.items: dict[str, list[tuple[int, str, dict]]] = {}
        self.paused: set[str] = set()
        self.head = 0

    def send(self, agent, kind, item) -> int:
        with self.lock:
            self.head += 1
            self.items.setdefault(agent, []).append((self.head, kind, item))
            return self.head

    def say(self, agent, text):
        return self.send(agent, "messages", {"message_id": f"m-{text}", "text": text})

    def stop(self, agent):
        return self.send(agent, "controls", {"kind": "stop_requested"})

    def request(self, method, path, body, key, headers=None):
        parts = path.split("?")[0].strip("/").split("/")
        with self.lock:
            if parts[-1] != "inbox":
                return super().request(method, path, body, key, headers)
            agent, after = parts[3], int(path.split("after=")[1])
            new = [i for i in self.items.get(agent, []) if i[0] > after]
            found = {"messages": [], "controls": [], "answers": []}
            for cursor, kind, item in new:
                found[kind].append({**item, "cursor": cursor})
            head = max([after, *(i[0] for i in new)])
            return 200, {}, {**found, "head": head, "paused": agent in self.paused, "killed": False}

    def statuses(self, agent) -> list[dict]:
        with self.lock:
            return [body["status"] for name, body, _ in self.reports if name == agent]


class Model:
    """One agent's model: each run plays the next script; ``before`` runs ahead of each call."""

    synthetic, provider_id, model = True, "fake", "fake-scripted"

    def __init__(self, *scripts):
        self.scripts, self.playing, self.goals = list(scripts), {}, []
        self.calls, self.before = 0, lambda: None

    def worst_case_cents(self, messages, tools):
        return 1

    def step(self, messages, tools):
        self.calls += 1
        self.before()
        goal = messages[0]["content"]["goal"]
        if goal not in self.playing or not any(m["role"] == "assistant" for m in messages):
            self.playing[goal] = FakeProvider(self.scripts.pop(0) if self.scripts else [DONE])
            self.goals.append(goal)
        return self.playing[goal].step(messages, tools)


class Blocked:
    """A model call that is under way until ``release``."""

    def __init__(self, model):
        self.entered, self.release = threading.Event(), threading.Event()
        model.before = self

    def __call__(self):
        self.entered.set()
        assert self.release.wait(WITHIN * 2)


class Host:
    """The supervisor's service loop in a thread of its own, as the control thread."""

    def __init__(self, tmp_path, models, **options):
        self.state, self.models, self.options = tmp_path / "state", models, options
        self.control, self.printed = Control(), []
        self.marker = tmp_path / "kill" / "agent-loop.kill"
        self.marker.parent.mkdir(mode=0o700)
        self.supervisor: AgentSupervisor | None = None
        self.thread = threading.Thread(target=self._serve, name="control", daemon=True)
        self.failed: BaseException | None = None

    def build(self, store, agent):
        return build_hosted_agent(
            profile(agent),
            AgentPolicy(agent=agent, project_id=PROJECT),
            store=store,
            registry=registry(),
            transport=self.control,
            provider=self.models[agent],
            spend_ledger=SpendLedger(SyntheticSpendControl(), PROJECT, "fake", "fake-scripted"),
            kill_marker=self.marker,
            memory=lambda: (None, None),
        )

    def _serve(self):
        try:
            store = ReasoningStore(self.state)
            options = dict(self.options)
            if "load" in options:
                load = options["load"]
                options["load"] = lambda name: load(self, store, name)
            self.supervisor = AgentSupervisor(
                store,
                [self.build(store, agent) for agent in self.models],
                out=self.printed.append,
                **options,
            )
            self.supervisor.serve(0.02)
        except BaseException as error:  # noqa: BLE001 - shown by ``__exit__``
            self.failed = error

    def __enter__(self):
        self.thread.start()
        eventually(lambda: self.supervisor or self.failed)
        return self

    def __exit__(self, *_):
        for model in self.models.values():
            if isinstance(model.before, Blocked):
                model.before.release.set()
        if self.supervisor is not None:
            self.supervisor.stop()
        self.thread.join(WITHIN)
        assert not self.thread.is_alive() and self.failed is None, self.failed
        assert not workers()

    def log(self) -> RunLog:
        return RunLog(ReasoningStore(self.state))

    def ended(self, agent) -> list[tuple[str, str]]:
        db = ReasoningStore(self.state).db
        return [
            tuple(row)
            for row in db.execute(
                "SELECT run_id, state FROM agent_run_events WHERE kind='state' AND run_id LIKE ? "
                "AND state IN ('completed','stopped','failed') ORDER BY observed_at",
                (f"{agent}.%",),
            )
        ]

    def state_of(self, agent):
        found = self.control.statuses(agent)
        return found[-1]["state"] if found else None


def workers() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("agent-")]


@pytest.fixture(autouse=True)
def every_pass_reports(monkeypatch):
    monkeypatch.setattr(agent_supervisor, "HEARTBEAT_SECONDS", 0.0)


# -- a long run holds up only itself ----------------------------------------------------------


def test_a_long_run_holds_up_no_other_agent(tmp_path):
    models = {ONE: Model(), TWO: Model([DONE], [ASKING, DONE])}
    blocked = Blocked(models[ONE])
    with Host(tmp_path, models) as host:
        assert blocked.entered.wait(WITHIN)
        eventually(lambda: len(host.ended(TWO)) == 1)  # its first check-in

        seen = len(host.control.statuses(TWO))
        eventually(lambda: len(host.control.statuses(TWO)) > seen + 2, "the heartbeat")
        host.control.say(TWO, "compare-both")
        eventually(lambda: host.state_of(TWO) == "waiting_owner", "the message")
        assert "compare-both" in models[TWO].goals[-1]

        host.control.stop(TWO)
        eventually(lambda: [s for _, s in host.ended(TWO)] == ["completed", "stopped"], "the stop")
        assert host.supervisor.stop_agent(TWO, WITHIN) is True
        assert workers() == [f"agent-{ONE}"]
        assert not blocked.release.is_set() and models[ONE].calls == 1 and not host.ended(ONE)


def test_an_agent_in_a_long_call_is_itself_heard_reported_and_stopped(tmp_path):
    models = {ONE: Model([READING, DONE], [DONE])}
    blocked = Blocked(models[ONE])
    with Host(tmp_path, models) as host:
        assert blocked.entered.wait(WITHIN)
        eventually(lambda: host.state_of(ONE) == "running")
        first = host.control.statuses(ONE)[-1]["current_run"]

        seen = len(host.control.statuses(ONE))
        host.control.say(ONE, "read-me-next")
        cursor = host.control.stop(ONE)
        status = eventually(
            lambda: next(
                (s for s in host.control.statuses(ONE)[seen:] if s["inbox_cursor"] == cursor), None
            )
        )
        assert status["state"] == "running" and status["pending_wake"] == ["owner_message"]
        assert status["directives"]["stops"][-1] == {
            "cursor": cursor, "runs": [first], "in_effect": False,
        }  # fmt: skip
        eventually(lambda: len(host.control.statuses(ONE)) > seen + 5, "the heartbeat")

        blocked.release.set()
        # The stop ends the run before its next call; then the message gets a run of its own.
        eventually(lambda: len(host.ended(ONE)) == 2)
        assert [s for _, s in host.ended(ONE)] == ["stopped", "completed"]
        assert host.ended(ONE)[0][0] == first and "read-me-next" in models[ONE].goals[-1]
        logged = [entry["seq"] for _, b, _ in host.control.reports for entry in b["log"]
                  if entry["run_id"] == first]  # fmt: skip
        assert logged == sorted(set(logged))  # two threads report; no line is sent twice


def test_a_paused_agent_starts_nothing_and_resumes(tmp_path):
    models = {ONE: Model(), TWO: Model()}
    host = Host(tmp_path, models)
    host.control.paused.add(TWO)
    with host:
        eventually(lambda: host.ended(ONE) and host.state_of(TWO) == "paused")
        host.control.say(TWO, "later")
        eventually(lambda: host.control.statuses(TWO)[-1]["pending_wake"])
        assert models[TWO].calls == 0
        host.control.paused.discard(TWO)
        eventually(lambda: host.ended(TWO))


def test_an_answer_the_ended_run_did_not_take_wakes_a_new_one(tmp_path):
    control, model = Control(), Model([ASKING, DONE])
    host = Host(tmp_path, {ONE: model})
    host.control = control
    with host:
        eventually(lambda: host.state_of(ONE) == "waiting_owner")
        run = host.control.statuses(ONE)[-1]["current_run"]
        question = host.control.statuses(ONE)[-1]["waiting_questions"][0]["question_id"]
        # Only the inbox carries it: the run's own signals never show the answer.
        control.send(ONE, "answers", {"run_id": run, "question_id": question, "answer": "Blue."})
        eventually(lambda: control.statuses(ONE)[-1]["inbox_cursor"] == control.head)
        assert len(model.goals) == 1
        control.stop(ONE)
        eventually(lambda: len(model.goals) == 2)
        assert "Blue." in model.goals[-1]


# -- one agent's failure ------------------------------------------------------------------------


@pytest.mark.parametrize("error", [OSError, SystemExit])
def test_a_crashing_worker_stops_neither_the_others_nor_the_control_thread(tmp_path, error):
    models = {ONE: Model(), TWO: Model()}

    def broken():
        raise error("broken")

    models[ONE].before = broken
    with Host(tmp_path, models) as host:
        eventually(lambda: host.state_of(ONE) == "tick_failed")
        eventually(lambda: host.ended(TWO))
        host.control.say(TWO, "still-there")
        eventually(lambda: len(host.ended(TWO)) == 2)
        assert host.thread.is_alive() and f"agent-{TWO}" in workers()

        models[ONE].before = lambda: None  # and it comes back by itself
        eventually(lambda: any(state == "completed" for _, state in host.ended(ONE)))
        eventually(lambda: host.state_of(ONE) == "idle")


def test_a_damaged_log_is_quarantined_beside_a_working_agent(tmp_path):
    models = {ONE: Model([ASKING, DONE], [DONE]), TWO: Model()}
    with Host(tmp_path, models) as host:
        eventually(lambda: host.state_of(ONE) == "waiting_owner")
        run = host.control.statuses(ONE)[-1]["current_run"]
        db = ReasoningStore(host.state).db
        db.execute("DROP TRIGGER agent_run_bodies_no_delete")
        db.execute(
            "DELETE FROM agent_run_bodies WHERE sha256 IN "
            "(SELECT body_sha256 FROM agent_run_events WHERE run_id=?)",
            (run,),
        )
        db.commit()
        eventually(lambda: any("quarantined" in line for line in host.printed))
        failed = [s for s in host.control.statuses(ONE) if s["state"] == "tick_failed"]
        assert max(s["health"]["consecutive_failures"] for s in failed) == QUARANTINE_AFTER
        eventually(lambda: any(state == "completed" for _, state in host.ended(ONE)))
        host.control.say(TWO, "unaffected")
        eventually(lambda: len(host.ended(TWO)) == 2)


# -- the workers' life ------------------------------------------------------------------------


def test_stopping_the_host_ends_every_worker(tmp_path):
    models = {ONE: Model(), TWO: Model()}
    with Host(tmp_path, models) as host:
        eventually(lambda: host.ended(ONE) and host.ended(TWO))
        assert workers() == [f"agent-{ONE}", f"agent-{TWO}"]
        host.supervisor.stop()
        host.thread.join(WITHIN)
        assert not host.thread.is_alive() and not workers()


def test_a_run_inside_a_call_does_not_hold_the_host_open(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_supervisor, "STOP_GRACE_SECONDS", 0.1)
    model = Model()
    blocked = Blocked(model)
    host = Host(tmp_path, {ONE: model})
    with host:
        assert blocked.entered.wait(WITHIN)
        host.supervisor.stop()
        host.thread.join(WITHIN)
        assert not host.thread.is_alive()
        assert any("resumes from its log" in line for line in host.printed)
        blocked.release.set()
        eventually(lambda: not workers())


def test_a_reload_replaces_the_worker_only_after_its_pass(tmp_path):
    loaded = []

    def load(host, store, name):
        loaded.append((name, [t for t in workers() if t == f"agent-{name}"]))
        if len(loaded) == 2:
            return RefusedAgent(name, "profile_refused", HostChannel(host.control, PROJECT))
        return host.build(store, name)

    model = Model()
    blocked = Blocked(model)
    with Host(tmp_path, {ONE: model}, load=load) as host:
        assert blocked.entered.wait(WITHIN)
        host.supervisor.reload_agent(ONE)
        seen = len(host.control.statuses(ONE))
        eventually(lambda: len(host.control.statuses(ONE)) > seen + 2, "the heartbeat")
        assert loaded == []  # the old worker still drives the run
        blocked.release.set()
        eventually(lambda: loaded == [(ONE, [])])
        host.control.say(ONE, "after-reload")
        eventually(lambda: len(host.ended(ONE)) == 2)

        host.supervisor.reload_agent(ONE)  # now its files are refused
        eventually(lambda: host.state_of(ONE) == "profile_refused")
        assert not workers()


# -- a shared cap -----------------------------------------------------------------------------


def side_by_side(tmp_path, work, count=2):
    """``work(store)`` in ``count`` threads at once, each with its own connection."""
    ReasoningStore(tmp_path / "state").close()
    start, found, errors = threading.Barrier(count), [], []

    def body(index):
        try:
            store = ReasoningStore(tmp_path / "state")
            start.wait(WITHIN)
            found.append(work(store, index))
            store.close()
        except BaseException as error:  # noqa: BLE001 - raised below
            errors.append(error)

    threads = [threading.Thread(target=body, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WITHIN)
    assert not errors and len(found) == count, errors
    return found


def slowly(function):
    """Leave time for another run between a check and what it allows."""

    def slow(*args, **kw):
        found = function(*args, **kw)
        time.sleep(0.1)
        return found

    return slow


class Remote:
    def __init__(self):
        self.sent = []

    def commit(self, spec, arguments, **kw):
        self.sent.append(arguments)
        return ToolOutcome(output={"campaign_id": f"cmp-{kw['run_id']}"})

    def direct(self, spec, arguments, **kw):
        self.sent.append(arguments)
        return ToolOutcome(output={"job_id": "job"})


def test_two_runs_never_commit_past_a_compute_cap_together(tmp_path):
    policy = AgentPolicy(
        agent=ONE, project_id=PROJECT, compute_cents_per_campaign=100, compute_cents_per_day=150,
        compute_cents_per_week=1000, max_live_campaigns=5,
    )  # fmt: skip
    remote, spec = Remote(), registry().spec("tessera_submit_campaign")

    def submit(store, index):
        budget = AgentBudget(policy, store, clock=time.time)
        budget.check_campaign = slowly(budget.check_campaign)
        return PolicyToolExecutor(remote, budget).commit(
            spec,
            {"spec": {"name": f"c{index}", "budget_cap_cents": 100}},
            preview_digest="d",
            idempotency_key=f"key-{index}",
            run_id=f"run-{index}",
        )

    outcomes = side_by_side(tmp_path, submit, count=3)
    refused = [o.refusal.code for o in outcomes if o.refusal is not None]
    assert refused == [AGENT_CAP_COMPUTE_DAY] * 2 and len(remote.sent) == 1
    budget = AgentBudget(policy, ReasoningStore(tmp_path / "state"), clock=time.time)
    assert budget.compute_charged() == (100, 100)


def test_model_calls_and_review_jobs_never_pass_the_daily_cap_together(tmp_path):
    policy = AgentPolicy(agent=ONE, project_id=PROJECT, model_cents_per_day=10)
    control, remote = SyntheticSpendControl(), Remote()

    class Review:
        name = REVIEW_SUBMIT_TOOL

    def spend(store, index):
        budget = AgentBudget(policy, store, clock=time.time)
        budget.model_spent_today = slowly(budget.model_spent_today)
        if index == 0:
            outcome = PolicyToolExecutor(remote, budget).direct(
                Review, {"budget_cents": 6}, idempotency_key="job", run_id="run-0"
            )
            return None if outcome.refusal is None else outcome.refusal.code
        ledger = AgentSpendLedger(SpendLedger(control, PROJECT, "fake", "fake-scripted"), budget)
        return ledger.reserve(f"run-{index}", 0, 6).code

    codes = side_by_side(tmp_path, spend, count=3)
    assert sorted(c or "" for c in codes) == ["", AGENT_CAP_MODEL_DAY, AGENT_CAP_MODEL_DAY]
    assert len(control.reservations) + len(remote.sent) == 1
    budget = AgentBudget(policy, ReasoningStore(tmp_path / "state"), clock=time.time)
    assert budget.model_spent_today() == 6


# -- module manifests -------------------------------------------------------------------------

NAME = "trading-evidence-manifest"
STATUS, UNIVERSE = "tessera_trading_secmaster_status", "tessera_trading_secmaster_universe"
PLATFORM = {
    "manifest_version": 2,
    "module": "platform",
    "tools": [
        {
            "name": "tessera_status", "method": "GET", "path": "/projects/{project_id}/status",
            "permission": "read", "loop_callable": True, "input_schema": {"type": "object"},
            "mutates": False, "idempotent": True, "idempotency_key_required": False,
            "refusal_codes": ["forbidden"],
        }
    ],
}  # fmt: skip


def evidence() -> dict:
    return json.loads(EVIDENCE.read_text(encoding="utf-8"))


def named(*tools, manifests=(NAME,)):
    return profile(ONE, tools=list(tools), module_manifests=list(manifests))


def install(directory, document, name=NAME):
    path = directory / f"{name}.json"
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    path.chmod(0o644)
    return path


def load(directory, found):
    return load_module_manifests(directory, found, trusted_uids=(UID,))


@pytest.fixture
def agents_dir(tmp_path):
    found = tmp_path / "agents"
    found.mkdir(mode=0o755)
    install(found, evidence())
    return found


def test_a_profile_gets_the_module_tools_it_lists_and_no_others(agents_dir):
    found = named("tessera_status", STATUS, UNIVERSE, "stop")
    documents = load(agents_dir, found)
    assert [e.name for d in documents for e in d.tools] == [STATUS, UNIVERSE]
    tools = registry_from_manifest(PLATFORM, documents)
    run = RunToolset.build(tools, found.tools)
    assert run.names == {"tessera_status", STATUS, UNIVERSE, "stop"}
    with pytest.raises(ToolRefused):
        tools.spec("tessera_trading_summary")  # in the manifest, not in the profile

    class Served:
        def request(self, method, path, body, key, headers=None):
            built = RunToolset.build(tools, body["names"])
            return 200, {}, {"catalog_digest": built.catalog_digest}

    check_toolset(Served(), tools, found.tools)
    # Listing a tool without naming its manifest, or in no manifest at all, gives nothing.
    with pytest.raises(ToolsetRefused, match="tool_not_allowed"):
        check_toolset(Served(), registry_from_manifest(PLATFORM), found.tools)
    assert load(agents_dir, named("tessera_status", manifests=())) == []


def test_a_module_read_goes_to_its_route_with_the_agents_own_credential(agents_dir):
    from tessera_agent.agent_loop import ControlToolExecutor, route_of

    spec = registry_from_manifest(PLATFORM, load(agents_dir, named(UNIVERSE))).spec(UNIVERSE)
    assert route_of(spec) == "direct"

    class Transport:
        asked = []

        def request(self, method, path, body, key, headers=None):
            self.asked.append((method, path, body, key))
            return 200, {}, {"securities": []}

    outcome = ControlToolExecutor(Transport(), PROJECT).direct(
        spec, {"on": "2026-01-02"}, idempotency_key="k", run_id="r"
    )
    assert outcome.refusal is None
    assert Transport.asked == [
        ("GET", "/trading/data/secmaster/universe?on=2026-01-02", None, None)
    ]


def test_the_platform_views_entry_of_a_module_tool_is_replaced_only_when_it_is_the_same_read():
    from tessera_control.tool_registry_loader import check_module_manifest

    module = check_module_manifest(evidence())
    listed = next(t for t in evidence()["tools"] if t["name"] == STATUS)
    seen = {**listed, "loop_callable": False}
    tools = registry_from_manifest({**PLATFORM, "tools": [*PLATFORM["tools"], seen]}, [module])
    assert tools.spec(STATUS).entry.loop_callable
    for change in ({"path": "/elsewhere"}, {"permission": "owner", "mcp_scope": None}):
        other = {**PLATFORM, "tools": [*PLATFORM["tools"], {**seen, **change}]}
        with pytest.raises(ProfileError, match="module_manifest_platform_tool"):
            registry_from_manifest(other, [module])


@pytest.mark.parametrize(
    "names",
    ["trading", ["../secrets"], ["/etc/passwd"], ["a.b"], ["UPPER"], [""], [7], [NAME, NAME],
     [f"m{i}" for i in range(9)]],
)  # fmt: skip
def test_an_unsafe_manifest_name_refuses_the_profile(names):
    with pytest.raises(ProfileError, match="module_manifest_name_invalid"):
        profile(ONE, module_manifests=names)


def test_an_unknown_or_malformed_manifest_is_refused(agents_dir, tmp_path):
    with pytest.raises(ProfileError, match="module_manifest_unknown"):
        load(agents_dir, named(STATUS, manifests=("no-such-manifest",)))
    good = evidence()
    for document, code in (
        ("{", "module_manifest_invalid"),
        ("[" * 100_000, "module_manifest_invalid"),
        ([], "module_manifest_invalid"),
        (json.dumps(str(EVIDENCE)), "module_manifest_invalid"),  # never a path to follow
        ({**good, "module": "platform.x"}, "manifest_reserved_module"),
        ({**good, "surprise": 1}, "module_manifest_invalid"),
        ({**good, "tools": [*good["tools"], good["tools"][0]]}, "module_manifest_invalid"),
    ):
        install(agents_dir, document, "bad")
        with pytest.raises(ProfileError, match=f"^{code}$"):
            load(agents_dir, named(STATUS, manifests=("bad",)))
    writable = install(agents_dir, good, "loose")
    writable.chmod(0o666)
    with pytest.raises(ProfileError):
        load(agents_dir, named(STATUS, manifests=("loose",)))
    (agents_dir / "linked.json").symlink_to(EVIDENCE)
    with pytest.raises(ProfileError):
        load(agents_dir, named(STATUS, manifests=("linked",)))


ORDER = {"name": "tessera_trading_place_order", "path": "/trading/orders"}
WRITE = {"method": "POST", "permission": "propose", "mutates": True,
         "idempotency_key_required": True}  # fmt: skip


@pytest.mark.parametrize(
    "change, code",
    [
        ({**ORDER, **WRITE}, "module_manifest_not_read_only"),
        (ORDER, "module_manifest_order_tool"),  # it only says that it is a read
        ({"name": "tessera_trading_peek", "path": "/trading/live"}, "module_manifest_order_tool"),
        ({"name": "tessera_trading_peek", "aliases": ["/broker/x"]}, "module_manifest_order_tool"),
        (WRITE, "module_manifest_not_read_only"),
        ({"cost_class": "metered_provider"}, "module_manifest_not_read_only"),
        ({"effect_class": "external_service"}, "module_manifest_not_read_only"),
        ({"name": "tessera_delegated_approve_campaign", "path": "/x", "loop_callable": False},
         "module_manifest_forbidden_tool"),
    ],
)  # fmt: skip
def test_no_order_write_or_forbidden_tool_is_ever_loaded(agents_dir, change, code):
    document = evidence()
    entry = {**document["tools"][0], **change}
    install(agents_dir, {**document, "tools": [*document["tools"][1:], entry]})
    # Refused whole, also when the profile does not list the bad entry.
    with pytest.raises(ProfileError, match=f"^{code}$"):
        load(agents_dir, named(STATUS))


def test_a_module_cannot_redefine_a_platform_or_owner_route(agents_dir):
    document = evidence()
    for path, code in (
        ("/credentials/{credential_id}", "module_manifest_owner_route"),
        ("/worker/state", "module_manifest_owner_route"),
    ):
        install(agents_dir, {**document, "tools": [{**document["tools"][0], "name": STATUS,
                                                    "path": path}]})  # fmt: skip
        with pytest.raises(ProfileError, match=code):
            registry_from_manifest(PLATFORM, load(agents_dir, named(STATUS)))
    install(agents_dir, {**document, "tools": [{**document["tools"][0], "name": "stop"}]})
    with pytest.raises(ProfileError, match="module_manifest_duplicate_tool"):
        registry_from_manifest(PLATFORM, load(agents_dir, named("stop")))


def test_the_committed_evidence_manifest_is_deterministic_and_read_only():
    text = EVIDENCE.read_text(encoding="utf-8")
    document = json.loads(text)
    assert text == json.dumps(document, indent=1, sort_keys=True) + "\n"
    names = [t["name"] for t in document["tools"]]
    assert names == sorted(set(names)) and {STATUS, UNIVERSE} <= set(names)
    for tool in document["tools"]:
        assert (tool["method"], tool["permission"], tool["mutates"]) == ("GET", "read", False)
        assert tool["mcp_scope"] == "data:read" and tool["path"].startswith("/trading/")
        assert not {"mode", "execute", "place_orders"} & set(tool["input_schema"]["properties"])


def test_the_committed_evidence_manifest_matches_the_packages_routes():
    for package in ("tessera_trading", "tessera_trading_historicaldata",
                    "tessera_trading_securitymaster"):  # fmt: skip
        pytest.importorskip(package)
    source = ROOT / "dev" / "trading_evidence_manifest.py"
    found = importlib.util.spec_from_file_location("trading_evidence_manifest", source)
    module = importlib.util.module_from_spec(found)
    found.loader.exec_module(module)
    assert module.render() == EVIDENCE.read_text(encoding="utf-8")


def test_the_service_refuses_only_the_agent_with_a_bad_manifest(tmp_path, monkeypatch, capsys):
    from tessera_agent import agent_credential_guard

    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_TESSERA_API_KEY"):
        monkeypatch.delenv(name, raising=False)  # the service refuses to start with one set
    agents = tmp_path / "agents"
    agents.mkdir(mode=0o755)
    install(agents, PLATFORM, "platform-agent-manifest")
    for agent, manifests in ((ONE, ["no-such-manifest"]), (TWO, [])):
        install(agents, {
            "version": 1, "agent": agent, "project_id": PROJECT, "goal": "Look.",
            "tools": ["tessera_status", "stop"], "module_manifests": manifests,
        }, agent)  # fmt: skip
        policy = AgentPolicy(agent=agent, project_id=PROJECT).as_dict()
        install(agents, {"version": 1, **policy}, f"{agent}.policy")
    credentials = tmp_path / "credentials"
    credentials.mkdir(mode=0o700)
    (credentials / "agent-token").write_text("token")
    (credentials / "agent-token").chmod(0o600)

    owner_only = agent_supervisor._owner_only_file
    monkeypatch.setattr(
        agent_supervisor,
        "_owner_only_file",
        lambda path, trusted, *a, **kw: owner_only(path, frozenset({UID}), *a, **kw),
    )
    load_policy = agent_supervisor.load_policy
    monkeypatch.setattr(
        agent_supervisor, "load_policy", lambda path, **kw: load_policy(path, trusted_uids=(UID,))
    )
    monkeypatch.setattr(agent_credential_guard, "check_agent_credential", lambda transport: None)
    monkeypatch.setattr(agent_supervisor, "check_toolset", lambda *args: None)
    monkeypatch.setattr(agent_supervisor, "HttpControlTransport", lambda *args: Control())
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    code = agent_supervisor.main(
        ["once", "--agents-dir", str(agents), "--state-dir", str(tmp_path / "state"),
         "--control-url", "http://127.0.0.1:1", "--destination", "agents.local",
         "--manifest", str(agents / "platform-agent-manifest.json")]
    )  # fmt: skip
    printed = capsys.readouterr()
    assert code == 0, printed.err
    assert json.loads(printed.out) == {ONE: "profile_refused", TWO: "idle"}
    assert f"{ONE}: profile_refused (module_manifest_unknown)" in printed.err

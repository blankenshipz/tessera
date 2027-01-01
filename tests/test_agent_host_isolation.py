"""One agent's trouble stays its own: a damaged log, a refused profile or a changed tool never stops
the host's other agents, a run that keeps failing is quarantined with its log kept, and the owner's
status says which. Scripted models, local stores and an in-memory control plane."""

from __future__ import annotations

import copy
import json
import os
import sys
import types

import pytest
from agent_host_support import AGENT, TOOLS, HostControl, HostRig, profile
from agent_loop_support import PROJECT, Harness, limits, registry

from tessera_agent import agent_credential_guard, agent_supervisor
from tessera_agent.agent_loop import DETAILS_TOOL, FakeProvider, SignalView, fold, tool_change
from tessera_agent.agent_policy import AgentPolicy
from tessera_agent.agent_run_log import RunLog
from tessera_agent.agent_supervisor import (
    MAX_GOAL,
    QUARANTINE_AFTER,
    REFUSED_RETRY_SECONDS,
    HostChannel,
    RefusedAgent,
    ToolsetRefused,
    check_toolset,
    compose_goal_parts,
)
from tessera_agent.remote_reasoning_store import RUN_RECOVERY_TABLES, ReasoningStore
from tessera_control.tool_registry import RunToolset

ONE, TWO, THREE = "a-one", "b-two", "c-three"
DONE = {"text": "Noted."}
ASKING = {"tool_calls": [{"name": "ask_owner", "arguments": {"question": "Which one?"}}]}
NEWER = {"state", "run_id", "parked_since"}


def _corrupt(rig, run_id):
    db = rig.store.db
    db.execute("DROP TRIGGER IF EXISTS agent_run_events_no_update")
    db.execute("UPDATE agent_run_events SET cost_cents=99 WHERE run_id=? AND seq=2", (run_id,))
    db.commit()


def _health(rig, agent):
    return next(b["status"] for a, b, _ in reversed(rig.control.reports) if a == agent)["health"]


def _park_on_question(rig, agent):
    """The named agent's next run asks its owner; the others have nothing to do."""
    rig.supervisor.book.add_wake(agent, "schedule", None, rig.now)
    rig.plays(ASKING, DONE)
    assert rig.tick(agent=agent) == "waiting_owner"
    return rig.runs(agent)[-1]


# -- one agent's failure ------------------------------------------------------------------------


def test_a_damaged_log_and_a_bad_profile_leave_the_third_agent_running(tmp_path):
    rig = HostRig(tmp_path, agents=(ONE, THREE))
    run_id = _park_on_question(rig, ONE)
    _corrupt(rig, run_id)
    channel = HostChannel(rig.control, PROJECT)
    rig.supervisor.refused[TWO] = RefusedAgent(TWO, "profile_refused", channel, at=rig.now)

    rig.supervisor.book.add_wake(THREE, "schedule", None, rig.now)
    rig.plays(DONE)
    rig.now += 15
    states = rig.supervisor.tick()
    assert states == {ONE: "tick_failed", TWO: "profile_refused", THREE: "idle"}
    assert rig.log.last_state(rig.runs(THREE)[-1])["state"] == "completed"
    assert len(rig.runs(THREE)) == 2
    health = _health(rig, ONE)
    assert (health["code"], health["run_id"]) == ("tick_failed", run_id)
    assert _health(rig, TWO)["code"] == "profile_refused" == _health(rig, TWO)["state"]
    assert _health(rig, THREE)["code"] is None


def test_three_failed_ticks_quarantine_the_run_and_start_a_fresh_one(tmp_path):
    rig = HostRig(tmp_path)
    run_id = _park_on_question(rig, AGENT)
    _corrupt(rig, run_id)
    before = [tuple(row.values()) for row in rig.log.events(run_id)]
    for failures in range(1, QUARANTINE_AFTER + 1):
        assert not rig.book.quarantined(run_id)
        assert rig.tick() == "tick_failed"
        health = _health(rig, AGENT)
        assert set(health) >= NEWER
        assert (health["code"], health["state"], health["run_id"]) == (
            "tick_failed", "tick_failed", run_id,
        )  # fmt: skip
        assert health["consecutive_failures"] == failures
    assert QUARANTINE_AFTER == 3 and rig.book.quarantined(run_id)

    rig.plays(DONE)
    assert rig.tick() == "idle"
    fresh = rig.runs()[-1]
    assert fresh != run_id and rig.log.last_state(fresh)["state"] == "completed"
    assert [tuple(row.values()) for row in rig.log.events(run_id)] == before  # the log is kept
    assert _health(rig, AGENT)["code"] is None

    rig.restart()  # a restarted host leaves it alone too
    runs = rig.runs()
    assert rig.tick() == "idle" and rig.runs() == runs


def test_a_quarantined_runs_undelivered_wake_goes_to_the_fresh_run(tmp_path):
    rig = HostRig(tmp_path)
    rig.say("Do not lose this.")

    def broken(messages, tools):
        raise OSError("disk")

    step, rig.provider.step = rig.provider.step, broken
    for _ in range(QUARANTINE_AFTER):
        assert rig.tick() == "tick_failed"
    lost = rig.runs()[-1]
    assert rig.book.quarantined(lost)
    rig.provider.step = step
    rig.plays(DONE)
    assert rig.tick() == "idle"
    assert rig.runs()[-1] != lost and "Do not lose this." in rig.provider.goals[-1]
    assert "run_quarantined" in rig.provider.goals[-1]


@pytest.mark.parametrize("ended", [True, False])
def test_a_run_with_an_unreadable_spec_is_quarantined_not_blocking_its_agent(tmp_path, ended):
    rig = HostRig(tmp_path)
    rig.say("Do not lose this.")
    step = rig.provider.step

    def broken(messages, tools):
        raise OSError("disk")

    if ended:  # it ended, and the host died before it settled the wake
        rig.plays(DONE)
        settle, rig.supervisor._settle_deliveries = rig.supervisor._settle_deliveries, lambda h: 0
        rig.tick()
        rig.supervisor._settle_deliveries = settle
    else:
        rig.provider.step = broken
        assert rig.tick() == "tick_failed"
        rig.provider.step = step
    lost = rig.runs()[-1]
    db = rig.store.db
    for (name,) in db.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='agent_runs'"
    ).fetchall():
        db.execute(f"DROP TRIGGER {name}")
    db.execute("UPDATE agent_runs SET spec_json='{' WHERE id=?", (lost,))
    db.commit()
    for _ in range(QUARANTINE_AFTER):
        if not rig.book.quarantined(lost):
            assert rig.tick() == "tick_failed"
    assert rig.book.quarantined(lost)
    rig.plays(DONE)
    assert rig.tick() == "idle"
    assert rig.runs()[-1] != lost and "Do not lose this." in rig.provider.goals[-1]
    assert rig.store.deliveries(AGENT)[-1]["state"] == "done"


def test_a_good_tick_ends_the_count(tmp_path):
    rig = HostRig(tmp_path)
    run_id = _park_on_question(rig, AGENT)
    run = rig.loop.run

    def broken(run_id):
        raise OSError("disk")

    for _ in range(2):
        for _ in range(QUARANTINE_AFTER - 1):
            rig.loop.run = broken
            assert rig.tick() == "tick_failed"
        rig.loop.run = run
        assert rig.tick() == "waiting_owner"
    assert not rig.book.quarantined(run_id) and rig.book.tick_failures(AGENT) == 0


def _break_inbox_message(rig, monkeypatch):
    rig.control.messages.append({"message_id": "msg-1", "cursor": 1})  # it has no text


def _break_inbox(rig, monkeypatch):
    def broken(*args):
        raise OSError("disk")

    monkeypatch.setattr(rig.supervisor, "_take_inbox", broken)


def _break_paused_report(rig, monkeypatch):
    request, report = rig.control.request, rig.supervisor._report

    def paused(method, path, body, key, headers=None):
        status, found, answer = request(method, path, body, key, headers)
        return status, found, {**answer, "paused": True} if "/inbox" in path else answer

    def broken(hosted, override, runs, current=None):
        if override == "paused":
            raise OSError("disk")
        return report(hosted, override, runs, current)

    monkeypatch.setattr(rig.control, "request", paused)
    monkeypatch.setattr(rig.supervisor, "_report", broken)


@pytest.mark.parametrize("break_host", [_break_inbox_message, _break_inbox, _break_paused_report])
def test_a_failure_outside_a_run_is_never_laid_to_the_parked_run(tmp_path, break_host):
    rig = HostRig(tmp_path)
    run_id = _park_on_question(rig, AGENT)
    with pytest.MonkeyPatch.context() as patch:
        break_host(rig, patch)
        for failures in range(1, QUARANTINE_AFTER + 3):
            assert rig.tick(120) == "tick_failed"
            health = _health(rig, AGENT)
            assert (health["code"], health["run_id"]) == ("tick_failed", None)
            assert health["consecutive_failures"] == failures
    assert not rig.book.quarantined(run_id)

    rig.control.messages.clear()
    driven, run = [], rig.loop.run
    rig.loop.run = lambda found: driven.append(found) or run(found)
    assert rig.tick(120) == "waiting_owner" and driven == [run_id]
    assert rig.runs()[-1] == run_id and rig.book.tick_failures(AGENT) == 0


def test_failures_outside_a_run_do_not_add_to_the_runs_count(tmp_path, monkeypatch):
    rig = HostRig(tmp_path)
    run_id = _park_on_question(rig, AGENT)
    with pytest.MonkeyPatch.context() as patch:
        _break_inbox(rig, patch)
        for _ in range(QUARANTINE_AFTER - 1):
            assert rig.tick() == "tick_failed"

    def broken(run_id):
        raise OSError("disk")

    monkeypatch.setattr(rig.loop, "run", broken)
    for failures in range(1, QUARANTINE_AFTER + 1):
        assert not rig.book.quarantined(run_id)
        assert rig.tick() == "tick_failed"
        assert _health(rig, AGENT)["consecutive_failures"] == failures
    assert rig.book.quarantined(run_id)


@pytest.mark.parametrize(
    "failed_on, counts",
    [
        ([None, None, "a"], [1, 2, 1]),
        (["a", "a", None, "a"], [1, 2, 1, 1]),
        (["a", None, "b"], [1, 1, 1]),
        (["a", "a", "b", "a"], [1, 2, 1, 1]),
        (["a", "a", "a"], [1, 2, 3]),
    ],
)
def test_only_failures_in_a_row_on_one_run_add_up(tmp_path, failed_on, counts):
    book = HostRig(tmp_path).book
    assert [book.tick_failed(AGENT, run_id) for run_id in failed_on] == counts


def test_the_report_says_since_when_a_run_is_parked(tmp_path):
    rig = HostRig(tmp_path)
    rig.say()
    rig.plays(DONE)
    rig.loop.sleep = lambda seconds: None
    poll = rig.loop.signals.poll
    rig.loop.signals.poll = lambda run_id: SignalView(unavailable=True)
    assert rig.tick() == "waiting_signals"
    since = rig.now
    rig.tick(120)
    health = _health(rig, AGENT)
    assert (health["code"], health["state"]) == ("waiting_signals", "waiting_signals")
    assert (health["run_id"], health["parked_since"]) == (rig.runs()[-1], since)
    rig.loop.signals.poll = poll
    assert rig.tick() == "idle"
    assert (_health(rig, AGENT)["code"], _health(rig, AGENT)["parked_since"]) == (None, None)


@pytest.mark.parametrize("status", [400, 422])
def test_an_older_control_plane_gets_the_report_it_knows(tmp_path, status):
    rig = HostRig(tmp_path)
    request, refused = rig.control.request, []

    def older(method, path, body, key, headers=None):
        if path.endswith("/reports") and (
            set(body["status"]["health"]) & NEWER or "parked_runs" in body["status"]
        ):
            refused.append(path)
            return status, {}, {"detail": "unknown field", "code": "invalid"}
        return request(method, path, body, key, headers)

    rig.control.request = older
    for _ in range(3):
        rig.say()
        rig.plays(DONE)
        assert rig.tick(120) == "idle"
    assert len(refused) == 1  # asked once, then remembered
    assert set(_health(rig, AGENT)) == {
        "code", "consecutive_failures", "last_failure_at", "undelivered_wakes",
    }  # fmt: skip


def test_a_refused_agent_is_tried_again_and_then_hosted(tmp_path):
    rig = HostRig(tmp_path, agents=(ONE, TWO))
    hosted, tried = rig.supervisor.agents.pop(TWO), []
    channel = HostChannel(rig.control, PROJECT)
    answers = [RefusedAgent(TWO, "toolset_refused", channel), hosted]
    rig.supervisor.refused[TWO] = RefusedAgent(TWO, "profile_refused", channel, at=rig.now)

    def load(name):
        tried.append(name)
        return answers.pop(0)

    rig.supervisor.load = load
    assert rig.tick(1, agent=TWO) == "profile_refused" and tried == []
    assert rig.tick(REFUSED_RETRY_SECONDS, agent=TWO) == "toolset_refused"
    assert _health(rig, TWO)["code"] == "toolset_refused"
    assert rig.tick(REFUSED_RETRY_SECONDS, agent=TWO) == "idle" and tried == [TWO, TWO]
    assert rig.supervisor.refused == {}


# -- tool compatibility ---------------------------------------------------------------------------

READ = "tessera_get_campaign"


class Served:
    """The control plane's toolset route, serving our tools with one edit made to them."""

    def __init__(self, edit=None):
        built = RunToolset.build(registry(), [READ, "tessera_status"])
        self.tools = {
            name: copy.deepcopy(spec.entry.model_dump(mode="json"))
            for name, spec in built.specs.items()
        }
        self.digest = built.catalog_digest
        if edit is not None:
            self.digest = "changed"
            edit(self.tools)

    def request(self, method, path, body, key, headers=None):
        assert (method, path) == ("POST", "/agent-tools/toolset")
        return 200, {}, {"catalog_digest": self.digest, "tools": list(self.tools.values())}


def _schema(**properties):
    return {"type": "object", "properties": properties}


def _edit(**changes):
    return lambda tools: tools[READ].update(changes)


@pytest.mark.parametrize(
    "edit",
    [
        None,
        lambda tools: tools.update(new={**tools[READ], "name": "tessera_new_tool"}),
        _edit(input_schema=_schema(verbose={"type": "boolean"})),
        _edit(output_schema=_schema(extra={"type": "string"})),
        _edit(refusal_codes=["forbidden", "invalid", "new_code"]),
    ],
    ids=["unchanged", "another-tool", "optional-argument", "answer-field", "refusal-code"],
)
def test_optional_additions_are_accepted(edit):
    check_toolset(Served(edit), registry(), [READ, "tessera_status", "stop"])


@pytest.mark.parametrize(
    "edit, code",
    [
        (lambda tools: tools.pop(READ), "tool_removed"),
        (_edit(permission="propose"), "tool_permission_changed"),
        (_edit(path="/v2/campaigns/{campaign_id}"), "tool_route_changed"),
        (_edit(method="POST"), "tool_route_changed"),
        (
            _edit(input_schema={**_schema(why={"type": "string"}), "required": ["why"]}),
            "tool_input_changed",
        ),
    ],
)
def test_a_breaking_change_refuses_the_agents_that_use_the_tool(edit, code):
    with pytest.raises(ToolsetRefused, match=code):
        check_toolset(Served(edit), registry(), [READ, "tessera_status"])


def test_argument_and_answer_schemas_are_compared_in_their_own_direction():
    entry = RunToolset.build(registry(), [READ]).specs[READ].entry.model_dump(mode="json")
    kind = {"type": "string", "enum": ["a", "b"]}
    ours = {**entry, "input_schema": _schema(kind=kind), "output_schema": _schema(kind=kind)}
    wider = _schema(kind={"type": "string", "enum": ["a", "b", "c"]})
    narrower = _schema(kind={"type": "string", "enum": ["a"]})
    assert tool_change(ours, ours) is None
    assert tool_change(ours, {**ours, "input_schema": wider}) is None
    assert tool_change(ours, {**ours, "input_schema": narrower}) == "tool_input_changed"
    assert tool_change(ours, {**ours, "output_schema": wider}) is None
    assert tool_change(ours, {**ours, "output_schema": _schema()}) == "tool_output_changed"


# -- the service's start --------------------------------------------------------------------------


class ServiceControl(HostControl):
    """Also serves the toolset route; ``tessera_status`` now needs another permission."""

    def request(self, method, path, body, key, headers=None):
        if path == "/agent-tools/toolset":
            built = RunToolset.build(registry(), body["names"])
            tools = [spec.entry.model_dump(mode="json") for spec in built.specs.values()]
            changed = [
                {**t, "permission": "owner"} if t["name"] == "tessera_status" else t for t in tools
            ]
            digest = built.catalog_digest if changed == tools else "changed"
            return 200, {}, {"catalog_digest": digest, "tools": changed}
        return super().request(method, path, body, key, headers)


@pytest.fixture
def service(tmp_path, monkeypatch, capsys):
    """Runs one pass of the service over an agents directory. Root ownership is this test's uid."""
    agents, control = tmp_path / "agents", ServiceControl()
    agents.mkdir(mode=0o700)
    read_file, read_policy = agent_supervisor._owner_only_file, agent_supervisor.load_policy
    uid = os.getuid()

    def owner_only(path, trusted, what="agent profile", **kw):
        return read_file(path, frozenset({uid}), what, **kw)

    monkeypatch.setattr(agent_supervisor, "_owner_only_file", owner_only)
    monkeypatch.setattr(
        agent_supervisor,
        "load_policy",
        lambda path, trusted_uids=(0,): read_policy(path, trusted_uids=(uid,)),
    )
    startup = types.ModuleType("tessera_agent.service_startup")
    startup.ADMISSION_FILE = "admission"
    startup.StartupBlocked = type("StartupBlocked", (ValueError,), {})
    startup.refuse_forbidden_environment = lambda env: None
    startup.credential_root = lambda env: tmp_path
    startup.token_reference = lambda root, name: "unused"
    startup.require_model_credential = startup.require_api_key_file = None
    monkeypatch.setitem(sys.modules, "tessera_agent.service_startup", startup)
    monkeypatch.setattr(agent_credential_guard, "check_agent_credential", lambda t: None)
    monkeypatch.setattr(agent_supervisor, "HttpControlTransport", lambda *a, **k: control)
    monkeypatch.setattr(agent_supervisor, "read_platform_manifest", lambda path: {})
    monkeypatch.setattr(agent_supervisor, "registry_from_manifest", lambda document: registry())

    def write(name, document):
        (agents / name).write_text(json.dumps(document))
        (agents / name).chmod(0o600)

    def host(agent, **changes):
        write("script.json", [DONE])
        raw = {
            "version": 1,
            "agent": agent,
            "project_id": PROJECT,
            "goal": "Study basis sets.",
            "tools": [READ, "stop"],
            "budget_cents_per_run": 20,
            "live_model": False,
            "provider": "scripted",
            "script_path": str(agents / "script.json"),
            **changes,
        }
        write(f"{agent}.json", raw)
        write(f"{agent}.policy.json", AgentPolicy(agent=agent, project_id=PROJECT).as_dict())

    def once():
        code = agent_supervisor.main(
            [
                "once",
                "--agents-dir", str(agents),
                "--state-dir", str(tmp_path / "service-state"),
                "--manifest", str(tmp_path / "manifest.json"),
                "--control-url", "http://127.0.0.1:9",
                "--destination", "agents.local",
            ]
        )  # fmt: skip
        return code, capsys.readouterr()

    return types.SimpleNamespace(host=host, once=once, control=control)


def test_the_service_hosts_the_good_agents_beside_the_refused_ones(service):
    service.host(ONE)
    service.host(TWO, surprise=True)
    service.host(THREE, tools=["tessera_status", "stop"])
    code, printed = service.once()
    assert code == 0, printed.err
    assert json.loads(printed.out.splitlines()[-1]) == {
        ONE: "idle", TWO: "profile_refused", THREE: "toolset_refused",
    }  # fmt: skip
    codes = {agent: body["status"]["health"]["code"] for agent, body, _ in service.control.reports}
    assert codes == {ONE: None, TWO: "profile_refused", THREE: "toolset_refused"}
    assert "tool_permission_changed" in printed.err


def test_the_service_starts_when_its_only_agent_is_refused(service):
    service.host(TWO, surprise=True)
    code, printed = service.once()
    assert code == 0 and json.loads(printed.out.splitlines()[-1]) == {TWO: "profile_refused"}


def test_the_service_refuses_to_start_without_agents(service):
    code, printed = service.once()
    assert code == 78 and "no_agents_configured" in printed.err


# -- the goal text ------------------------------------------------------------------------------


def _wake(messages, text):
    items = [{"message_id": f"msg-{i}", "text": f"{i}:{text}"} for i in range(messages)]
    updates = [
        {"proposal_id": f"prop-{i}", "campaign_id": f"camp-{i}", "state": "succeeded"}
        for i in range(5)
    ]
    return {
        "reasons": ["owner_message", "campaign_finished"],
        "payload": {"owner_message": items, "campaign_finished": updates},
    }


def test_a_short_goal_is_whole():
    goal, details = compose_goal_parts(profile(), _wake(2, "hello"))
    assert details is None and "0:hello" in goal and DETAILS_TOOL not in goal


@pytest.mark.parametrize("messages", [3, 60])
def test_a_long_goal_keeps_every_id_and_the_whole_text_behind_it(messages):
    goal, details = compose_goal_parts(profile(), _wake(messages, "x" * 4000))
    assert len(goal) <= MAX_GOAL and DETAILS_TOOL in goal
    for i in range(messages):
        assert f"[msg-{i}]" in goal and f"{i}:" + "x" * 4000 in details
    for i in range(5):
        assert f"prop-{i}" in goal and f"camp-{i}" in goal


def test_ids_that_do_not_fit_are_counted_and_kept_in_the_details():
    goal, details = compose_goal_parts(profile(), _wake(3000, "hi"))
    assert len(goal) <= MAX_GOAL and "more item ids are only in" in goal
    assert all(f"[msg-{i}]" in details for i in range(3000))


def test_a_run_reads_the_whole_text_page_by_page(tmp_path):
    rig = HostRig(tmp_path)
    text = "".join(f"{i:05d}," for i in range(1200))
    rig.say(text)
    rig.say(text)

    def page(number):
        return {"tool_calls": [{"name": DETAILS_TOOL, "arguments": {"page": number}}]}

    rig.plays(page(1), page(2), page(3), page(4), DONE)
    assert rig.tick() == "idle" and DETAILS_TOOL in rig.provider.tools
    run_id = rig.runs()[-1]
    results = [m["content"] for m in fold(rig.log, run_id).messages if m.get("role") == "tool"]
    pages = [r["output"] for r in results if "output" in r]
    assert [p["page"] for p in pages] == [1, 2, 3] and {p["pages"] for p in pages} == {3}
    assert "".join(p["text"] for p in pages).count(text) == 2
    assert results[-1]["refusal"]["code"] == "invalid_request"  # there is no fourth page


# -- a store written before run recovery -----------------------------------------------------------


def test_a_version_1_store_with_a_parked_run_upgrades_and_resumes(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    create = RunLog.create_run

    def older(self, run_id, spec, **kw):  # as it was recorded then
        return create(self, run_id, {k: v for k, v in spec.items() if k != "loop_rules"}, **kw)

    monkeypatch.setattr(RunLog, "create_run", older)
    monkeypatch.setattr("tessera_agent.agent_loop.SYSTEM_PROMPT_VERSION", "v1")
    script = [ASKING, {"text": "Used the smaller one."}]
    out = h.loop(script).start("open", "g", allowlist=TOOLS, limits=limits())
    assert out.state == "waiting_owner"
    monkeypatch.undo()
    for statement in RUN_RECOVERY_TABLES:
        if statement.startswith("CREATE TABLE"):
            h.store.db.execute(f"DROP TABLE {statement.split()[5]}")
    h.store.db.execute("PRAGMA user_version=1")
    h.store.db.commit()
    rows = h.events("open")
    h.store.close()

    h.store = ReasoningStore(tmp_path / "state")
    h.log = RunLog(h.store)
    assert h.store.db.execute("PRAGMA user_version").fetchone()[0] == 2
    assert h.events("open") == rows and h.store.parked_runs() == []
    loop = h.loop(script, provider=FakeProvider(script))
    assert loop.run("open").state == "waiting_owner"
    loop.answer("open", out.question["question_id"], "The smaller one.")
    done = loop.run("open")
    assert (done.state, done.final_text) == ("completed", "Used the smaller one.")
    h.store.close()

"""A mutating agent call whose outcome is not known: never a refusal, held against the caps,
re-sent under its own key and settled before anything else. Scripted model and local stores only;
the campaign cases run the real control plane in process."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from agent_loop_support import ALL_TOOLS, PROJECT, Clock, Harness, limits
from test_agent_policy import AGENT, submit
from test_agent_policy import World as PolicyWorld
from test_agent_tool_preview_commit import SUBMIT
from test_agent_tool_preview_commit import World as ControlWorld

from tessera_agent.agent_loop import (
    AgentLoop,
    ControlToolExecutor,
    FakeProvider,
    LocalSignals,
    ToolOutcome,
    fold,
    replay,
    unresolved_commits,
)
from tessera_agent.agent_policy import (
    AgentBudget,
    AgentPolicy,
    PolicyToolExecutor,
    classify_outcome,
    settles,
    submission_spec_sha256,
)
from tessera_agent.model_spend_client import SpendLedger
from tessera_agent.remote_reasoning_store import (
    RUN_RECOVERY_TABLES,
    SIDECAR_SCHEMA_VERSION,
    ReasoningStore,
)
from tessera_control import agent_tool_preview as ap
from tessera_control import recovery
from tessera_control.db_idempotency_trim import trim_idempotency
from tessera_control.mcp_taint_rules import MALFORMED_LABEL
from tessera_control.tool_registry import Refusal

LOST = [
    pytest.param((500, {"detail": "Internal server error.", "code": "internal_error"}), id="500"),
    pytest.param((503, {"detail": "busy", "code": "store_busy"}), id="503"),
    pytest.param(TimeoutError("timed out"), id="timeout"),
    pytest.param(ConnectionResetError("reset"), id="reset"),
    pytest.param(ValueError("not JSON"), id="corrupt"),
    pytest.param((201, None), id="empty"),
    pytest.param((201, {"status": 201}), id="truncated"),
]


class Faulty:
    """A transport over ``inner`` whose next answers to matching writes are replaced.
    ``landed``: the request reached the control plane first (only the answer is lost)."""

    def __init__(self, inner, match):
        self.inner, self.match = inner, match
        self.faults: list = []
        self.landed = True
        self.sent: list[tuple[str, str | None]] = []

    def request(self, method, path, body, key, headers=None):
        if method == "GET" or not path.endswith(self.match):
            return self.inner.request(method, path, body, key, headers)
        self.sent.append((path, key))
        fault = self.faults.pop(0) if self.faults else None
        if fault is None:
            return self.inner.request(method, path, body, key, headers)
        if self.landed:
            self.inner.request(method, path, body, key, headers)
        if isinstance(fault, Exception):
            raise fault
        status, answer = fault
        return status, {}, answer

    @property
    def keys(self):
        return {key for _, key in self.sent}


class World(PolicyWorld):
    """The policy world with a faulty transport and no real waiting."""

    def __init__(self, tmp_path, match="/commit", policy=True, **caps):
        super().__init__(tmp_path, **caps)
        self.wire = Faulty(self.h.control, match)
        inner = ControlToolExecutor(self.wire, PROJECT)
        self.executor = PolicyToolExecutor(inner, self.budget) if policy else inner
        self.slept: list[float] = []

    def loop(self, script, subtasks=None):
        return AgentLoop(
            store=self.h.store,
            registry=self.h.registry,
            provider=FakeProvider(script, subtasks),
            executor=self.executor,
            ledger=SpendLedger(self.h.spend, PROJECT, "fake", "fake-scripted"),
            signals=LocalSignals(self.h.log, self.h.marker),
            project_id=PROJECT,
            clock=self.h.clock,
            sleep=self.slept.append,
        )

    def last(self, run_id):
        return self.h.log.last_state(run_id)

    def replays(self, run_id):
        return replay(self.h.store, run_id, self.h.registry).rows


SCRIPT = [{"tool_calls": [submit()]}, {"text": "Submitted."}]


# -- classification -----------------------------------------------------------------------------


def _certainty(answer):
    class Wire:
        def request(self, *args, **kw):
            if isinstance(answer, Exception):
                raise answer
            return answer[0], {}, answer[1]

    executor = ControlToolExecutor(Wire(), PROJECT)
    spec = SimpleNamespace(name=SUBMIT)
    return classify_outcome(
        executor.commit(spec, {}, preview_digest="d", idempotency_key="k", run_id="r")
    )


@pytest.mark.parametrize("answer", LOST)
def test_an_answer_that_proves_nothing_is_unknown(answer):
    assert _certainty(answer) == "unknown"


@pytest.mark.parametrize(
    "answer, expected",
    [
        ((201, {"result": {"id": "c"}}), "succeeded"),
        ((409, {"detail": "expired", "code": "preview_expired"}), "definitely_refused"),
        ((409, {"detail": "The revision changed."}), "definitely_refused"),
        ((422, {"detail": "bad", "code": "invalid_request"}), "definitely_refused"),
        ((404, {"detail": "Not found."}), "definitely_not_sent"),
        ((409, {"detail": "unreadable"}), "unknown"),
        ((408, {"detail": "x", "code": "timeout"}), "unknown"),
        ((429, {"detail": "x", "code": "slow_down"}), "unknown"),
        ((302, None), "unknown"),
    ],
)
def test_the_other_answers(answer, expected):
    assert _certainty(answer) == expected


def test_a_local_refusal_was_not_sent_and_settles_nothing():
    local = ToolOutcome(refusal=Refusal("sealed_partition", "no"))
    assert classify_outcome(local) == "definitely_not_sent" and not settles(local)
    credential = ToolOutcome(refusal=Refusal("forbidden", "no"), http_status=403)
    assert classify_outcome(credential) == "definitely_refused" and not settles(credential)
    assert settles(ToolOutcome(refusal=Refusal("preview_expired", "no"), http_status=409))
    assert settles(ToolOutcome(output={}))


# -- the loop with a policy ---------------------------------------------------------------------


@pytest.mark.parametrize("fault", LOST)
def test_a_lost_answer_is_settled_inline_with_one_campaign(tmp_path, fault):
    w = World(tmp_path)
    w.wire.faults = [fault]
    out = w.run("r1", SCRIPT)
    assert out.state == "completed"
    assert len(w.wire.sent) == 2 and len(w.wire.keys) == 1
    assert w.h.control.effects == 1 and w.refusals("r1") == []
    (proposal,) = w.budget.proposals.list(agent=AGENT)
    assert (proposal["state"], proposal["campaign_id"]) == ("submitted", "cmp-1")
    assert w.budget.compute_charged() == (80, 80) and w.budget.live_campaigns() == 1
    assert w.h.store.open_commit_intents() == [] and w.h.log.open_intents("r1") == []
    assert w.replays("r1") == len(w.h.events("r1"))


@pytest.mark.parametrize("fault", LOST)
def test_three_unknown_answers_park_the_run_and_hold_the_caps(tmp_path, fault):
    w = World(tmp_path, max_live_campaigns=5)
    w.wire.faults, w.wire.landed = [fault] * 3, False
    out = w.run("r1", SCRIPT)
    assert out.state == "waiting_outcome" and w.slept == [0.5, 1.0]
    assert len(w.wire.sent) == 3 and len(w.wire.keys) == 1
    assert w.refusals("r1") == []
    (proposal,) = w.budget.proposals.list(agent=AGENT)
    assert proposal["state"] == "proposed"  # never "refused"
    assert w.budget.compute_charged() == (80, 80) and w.budget.live_campaigns() == 1
    assert w.budget.view()["unresolved_submissions"] == 1

    st = fold(w.h.log, "r1")
    (held,) = unresolved_commits(st)
    assert {held["idempotency_key"]} == w.wire.keys
    parked = w.h.store.parked_run("r1")
    assert parked["parked_state"] == "waiting_outcome"
    assert parked["parked_since"] == st.parked_since is not None
    assert [i["idempotency_key"] for i in parked["unresolved_intents"]] == list(w.wire.keys)
    (open_intent,) = w.h.log.open_intents("r1")
    assert open_intent["outcome_unknown"] and open_intent["tool_name"] == SUBMIT

    # Another run may not send the same specification, but may send another one.
    again = w.run("r2", SCRIPT)
    assert again.state == "completed"
    assert w.refusals("r2") == [(SUBMIT, "submission_outcome_unknown")]
    w.run("r3", [{"tool_calls": [submit(name="Another question?")]}, {"text": "ok"}])
    assert w.h.control.effects == 1 and w.budget.compute_charged() == (160, 160)

    # Settled by a restarted host, under the same key, before any new model step.
    out = w.loop(SCRIPT).run("r1")
    assert out.state == "completed" and len({k for _, k in w.wire.sent[:3] + w.wire.sent[-1:]}) == 1
    assert w.h.control.effects == 2 and w.budget.compute_charged() == (160, 160)
    assert w.h.store.parked_run("r1")["parked_state"] is None
    kinds = [(e["kind"], e["state"]) for e in w.h.events("r1")]
    parked_at = kinds.index(("state", "waiting_outcome"))
    assert [k for k, _ in kinds[parked_at + 1 :]] == ["tool_call", "state", "model_call", "state"]
    assert w.replays("r1") == len(kinds)


def test_an_unresolved_submission_uses_up_the_live_campaign_cap(tmp_path):
    w = World(tmp_path)  # one live campaign
    w.wire.faults = [TimeoutError()] * 3
    assert w.run("r1", SCRIPT).state == "waiting_outcome"
    w.run("r2", [{"tool_calls": [submit(name="Another question?")]}, {"text": "ok"}])
    assert w.refusals("r2") == [(SUBMIT, "agent_cap_concurrency")]


def test_a_parked_run_that_learns_nothing_adds_no_rows(tmp_path):
    w = World(tmp_path)
    w.wire.faults = [TimeoutError()] * 9
    w.run("r1", SCRIPT)
    rows, since = len(w.h.events("r1")), w.h.store.parked_run("r1")["parked_since"]
    w.h.clock.now += 3600
    for _ in range(2):
        assert w.loop(SCRIPT).run("r1").state == "waiting_outcome"
    assert len(w.h.events("r1")) == rows and w.replays("r1") == rows
    assert w.h.store.parked_run("r1")["parked_since"] == since
    # The hour it waited is not run time: the run still finishes.
    assert w.loop(SCRIPT).run("r1").state == "completed"


def test_a_definite_refusal_on_resume_releases_the_hold(tmp_path):
    w = World(tmp_path)
    w.wire.faults, w.wire.landed = [TimeoutError()] * 3, False
    w.run("r1", SCRIPT)
    assert w.budget.live_campaigns() == 1
    w.h.control.refuse_commit = ["budget_exceeded"]
    assert w.loop(SCRIPT).run("r1").state == "completed"
    assert w.refusals("r1") == [(SUBMIT, "budget_exceeded")]
    assert w.budget.compute_charged() == (0, 0) and w.budget.live_campaigns() == 0
    (key,) = w.wire.keys
    assert w.h.store.commit_intent(key)["resolution"] == "definitely_refused"
    assert w.replays("r1") == len(w.h.events("r1"))


def test_a_credential_refusal_of_a_resend_settles_nothing(tmp_path):
    w = World(tmp_path)
    forbidden = (403, {"detail": "expired token", "code": "forbidden"})
    w.wire.faults = [TimeoutError(), forbidden, forbidden]
    assert w.run("r1", SCRIPT).state == "waiting_outcome"
    assert w.budget.live_campaigns() == 1
    assert w.loop(SCRIPT).run("r1").state == "completed" and w.h.control.effects == 1


BEFORE_LOOKUP = [
    pytest.param((409, {"detail": "no", "code": "tool_unavailable"}), id="unavailable"),
    pytest.param((409, {"detail": "no", "code": "tool_not_allowed"}), id="not-allowed"),
    pytest.param((409, {"detail": "no", "code": "invalid_request"}), id="invalid"),
    pytest.param((422, {"detail": "Invalid request."}), id="unprocessable"),
]


@pytest.mark.parametrize("answer", BEFORE_LOOKUP)
def test_a_refusal_before_the_key_lookup_settles_no_resend(tmp_path, answer):
    w = World(tmp_path)
    w.wire.faults = [TimeoutError(), answer, answer]  # the first request created the campaign
    assert w.run("r1", SCRIPT).state == "waiting_outcome"
    assert w.budget.live_campaigns() == 1 and w.budget.compute_charged() == (80, 80)
    (key,) = w.wire.keys
    assert w.h.store.commit_intent(key)["resolution"] is None
    assert w.loop(SCRIPT).run("r1").state == "completed" and w.h.control.effects == 1
    assert w.h.store.commit_intent(key)["resolution"] == "succeeded"
    assert w.budget.live_campaigns() == 1


@pytest.mark.parametrize("answer", BEFORE_LOOKUP)
def test_a_first_send_refused_before_the_key_lookup_is_a_plain_refusal(tmp_path, answer):
    w = World(tmp_path)
    w.wire.faults, w.wire.landed = [answer], False
    assert w.run("r1", SCRIPT).state == "completed"
    assert len(w.wire.sent) == 1 and w.budget.live_campaigns() == 0
    assert w.h.store.open_commit_intents() == []


def test_an_expired_preview_on_resume_is_previewed_again(tmp_path):
    w = World(tmp_path)
    w.wire.faults, w.wire.landed = [TimeoutError()] * 3, False
    w.run("r1", SCRIPT)
    w.h.control.expire_all()
    w.h.control.effects += 1  # the state moved, so the next preview has another digest
    assert w.loop(SCRIPT).run("r1").state == "completed"
    assert len(w.wire.keys) == 2 and len(w.h.control.commits) == 1
    assert w.budget.live_campaigns() == 1 and w.h.store.open_commit_intents() == []
    assert w.replays("r1") == len(w.h.events("r1"))


@pytest.mark.parametrize("code", ["budget_exceeded", "self_approval"])
def test_a_definite_refusal_never_parks(tmp_path, code):
    w = World(tmp_path)
    w.h.control.refuse_commit = [code]
    assert w.run("r1", SCRIPT).state == "completed"
    assert len(w.wire.sent) == 1 and w.slept == []
    assert w.refusals("r1") == [(SUBMIT, code)]
    assert w.budget.live_campaigns() == 0 and w.h.store.open_commit_intents() == []


def test_a_call_definitely_not_made_never_parks(tmp_path):
    w = World(tmp_path)
    w.wire.faults, w.wire.landed = [(404, {"detail": "Not found."})], False
    assert w.run("r1", SCRIPT).state == "completed"
    assert len(w.wire.sent) == 1 and w.budget.live_campaigns() == 0
    (key,) = w.wire.keys
    assert w.h.store.commit_intent(key)["resolution"] == "definitely_not_sent"


def test_a_crash_during_the_send_keeps_the_hold(tmp_path):
    w = World(tmp_path)
    w.h.control.crash_after_commit = True
    with pytest.raises(SystemExit):
        w.run("r1", SCRIPT)
    assert w.budget.live_campaigns() == 1  # sent, no answer seen
    assert w.loop(SCRIPT).run("r1").state == "completed"
    assert w.h.control.effects == 1 and w.budget.live_campaigns() == 1


def test_a_stop_while_parked_records_the_unresolved_call(tmp_path):
    w = World(tmp_path)
    w.wire.faults = [TimeoutError()] * 3
    w.run("r1", SCRIPT)
    w.loop(SCRIPT).stop("r1")
    assert w.loop(SCRIPT).run("r1").state == "stopped"
    assert len(w.wire.sent) == 3  # never re-sent once stopped
    guard = next(e for e in w.h.events("r1") if e["kind"] == "guard")
    observed = w.h.log.body(guard["body_sha256"])["observed"]
    assert observed["unresolved_commits"][0]["idempotency_key"] in w.wire.keys
    assert w.budget.live_campaigns() == 1  # it may still have created the campaign
    assert w.replays("r1") == len(w.h.events("r1"))


# -- direct calls and subtasks --------------------------------------------------------------------

OBSERVE = "tessera_record_observation"
OBSERVING = [
    {"tool_calls": [{"id": "o", "name": OBSERVE, "arguments": {"text": "x"}}]},
    {"text": "Recorded."},
]


@pytest.mark.parametrize(
    "fault", [(502, {"detail": "x"}), TimeoutError(), ConnectionResetError(), (201, None)]
)
@pytest.mark.parametrize("policy", [True, False])
def test_a_direct_call_is_tracked_and_settled(tmp_path, fault, policy):
    w = World(tmp_path, match="/observations", policy=policy)
    w.wire.faults = [fault] * 3
    assert w.run("r1", OBSERVING, tools=ALL_TOOLS).state == "waiting_outcome"
    assert len(w.wire.sent) == 3 and len(w.wire.keys) == 1 and w.refusals("r1") == []
    (held,) = w.h.store.open_commit_intents(run_id="r1")
    assert held["tool_name"] == OBSERVE and {held["idempotency_key"]} == w.wire.keys
    assert w.h.log.open_intents("r1")[0]["call_id"] == "o"
    assert w.loop(OBSERVING).run("r1").state == "completed"
    assert len(w.wire.keys) == 1 and w.h.store.open_commit_intents() == []
    assert w.h.log.open_intents("r1") == []
    assert w.replays("r1") == len(w.h.events("r1"))


def test_a_direct_refusal_is_answered_at_once(tmp_path):
    w = World(tmp_path, match="/observations")
    w.wire.faults = [(409, {"detail": "The revision changed."})]
    assert w.run("r1", OBSERVING, tools=ALL_TOOLS).state == "completed"
    assert len(w.wire.sent) == 1 and len(w.refusals("r1")) == 1


def test_a_failed_read_is_a_refusal_not_an_open_call(tmp_path):
    w = World(tmp_path)
    w.h.control.request = lambda *a, **k: (503, {}, {"detail": "busy", "code": "store_busy"})
    script = [{"tool_calls": [{"name": "tessera_status", "arguments": {}}]}, {"text": "ok"}]
    assert w.run("r1", script, tools=ALL_TOOLS).state == "completed"
    assert w.refusals("r1") == [("tessera_status", "store_busy")]


def test_a_parent_waits_with_its_subtask(tmp_path):
    w = World(tmp_path, match="/observations")
    w.wire.faults = [TimeoutError()] * 6
    task = {"goal": "observe", "tool_allowlist": [OBSERVE], "budget_cents": 5, "max_steps": 3}
    script = [
        {"tool_calls": [{"id": "sub", "name": "spawn_subtask", "arguments": task}]},
        {"text": "Done."},
    ]
    subtasks = {"observe": OBSERVING}
    out = w.loop(script, subtasks).start("r1", "g", allowlist=ALL_TOOLS, limits=limits())
    assert out.state == "waiting_outcome"
    assert w.last("r1")["code"] == "subtask_outcome_unknown"
    assert fold(w.h.log, "r1").reserved_children == {"sub": 5}
    assert w.loop(script, subtasks).run("r1").state == "waiting_outcome"
    assert w.loop(script, subtasks).run("r1").state == "completed"
    assert len(w.wire.keys) == 1
    w.replays("r1")


# -- the real control plane ---------------------------------------------------------


class AppTransport:
    def __init__(self, world):
        self.world = world

    def request(self, method, path, body, key, headers=None):
        sent = {**self.world.headers, **dict(headers or {})}
        if key is not None:
            sent["Idempotency-Key"] = key
        found = self.world.client.request(method, path, json=body, headers=sent)
        return found.status_code, dict(found.headers), found.json()


def test_a_campaign_whose_answer_was_lost_is_found_after_its_preview_expired(tmp_path, monkeypatch):
    (tmp_path / "control").mkdir(mode=0o700)
    control = ControlWorld(tmp_path / "control")
    arguments = control.args()
    cap = arguments["spec"]["budget_cap_cents"]
    wire = Faulty(AppTransport(control), "/commit")
    store = ReasoningStore(tmp_path / "host")
    policy = AgentPolicy(
        agent=AGENT,
        project_id=control.project,
        compute_cents_per_campaign=cap,
        compute_cents_per_day=10 * cap,
        compute_cents_per_week=10 * cap,
    )
    budget = AgentBudget(policy, store, clock=Clock())
    gate = PolicyToolExecutor(ControlToolExecutor(wire, control.project), budget)
    spec = SimpleNamespace(name=SUBMIT)
    shown = gate.preview(spec, arguments, as_of_cursor=None, run_id="r1")
    assert shown.refusal is None, shown.refusal
    sent = {"preview_digest": shown.preview_digest, "idempotency_key": "k1", "run_id": "r1"}
    wire.faults = [ConnectionResetError()]
    assert classify_outcome(gate.commit(spec, arguments, **sent)) == "unknown"
    ((created,),) = control.rows("SELECT id FROM campaigns")
    assert budget.compute_charged() == (cap, cap) and budget.live_campaigns() == 1

    later = ap._now() + timedelta(minutes=16)
    monkeypatch.setattr(ap, "_now", lambda: later)
    for _ in range(2):
        again = gate.commit(spec, arguments, **sent)
        assert again.refusal is None and again.output["id"] == created
    assert control.rows("SELECT count(*) FROM campaigns") == [(1,)]
    assert budget.compute_charged() == (cap, cap) and budget.live_campaigns() == 1
    assert budget.proposals.list(agent=AGENT)[0]["campaign_id"] == created
    # Another key on the expired, used preview is still refused.
    other = control.commit(arguments, shown.preview_digest, key="k2")
    assert other.status_code == 409 and other.json()["code"] == "preview_expired"
    store.close()


def test_the_commit_route_refuses_before_the_key_lookup(tmp_path):
    """The campaign exists under the key, yet these answers come first: none settles it."""
    control = ControlWorld(tmp_path)
    arguments = control.args()
    digest = control.preview(arguments).json()["preview_digest"]
    assert control.commit(arguments, digest, key="k1").status_code == 201
    wire = AppTransport(control)
    executor = ControlToolExecutor(wire, control.project)
    sent = {"preview_digest": digest, "idempotency_key": "k1", "run_id": None}

    def again(name=SUBMIT, wanted=arguments):
        return executor.commit(SimpleNamespace(name=name), wanted, **sent)

    tools = control.client.app.state.tool_registry
    entry = tools._entries[SUBMIT]
    found = []
    for changed in (
        {"available": False},
        {"loop_callable": False},
        {"preview_commit": False},
    ):
        tools._entries[SUBMIT] = entry.model_copy(update=changed)
        found.append(again())
    del tools._entries[SUBMIT]
    found.append(again())
    tools._entries[SUBMIT] = entry
    found.append(again(wanted=[]))  # the body itself is refused
    assert [(o.http_status, o.refusal.code) for o in found] == [
        (409, "tool_unavailable"),
        (409, "tool_not_allowed"),
        (409, "invalid_request"),
        (409, "tool_not_allowed"),
        (422, "invalid_request"),
    ]
    assert not any(settles(outcome) for outcome in found)
    assert settles(again()) and control.rows("SELECT count(*) FROM campaigns") == [(1,)]


def test_a_replay_survives_the_purge_of_its_preview(tmp_path, monkeypatch):
    control = ControlWorld(tmp_path)
    arguments = control.args()
    digest = control.preview(arguments).json()["preview_digest"]
    first = control.commit(arguments, digest, key="k1").json()
    later = ap._now() + timedelta(minutes=16)
    monkeypatch.setattr(ap, "_now", lambda: later)
    control.preview(control.args(budget_cap_cents=9))  # purges expired previews
    assert control.rows("SELECT 1 FROM agent_tool_previews WHERE preview_digest=?", digest) == []
    again = control.commit(arguments, digest, key="k1")
    assert again.json()["replayed"] is True
    assert again.json()["result"]["id"] == first["result"]["id"]


def test_a_commit_that_lands_during_the_resends_checks_is_replayed(tmp_path, monkeypatch):
    """The first request commits after the re-send looked its key up and found nothing."""
    control = ControlWorld(tmp_path)
    arguments = control.args()
    digest = control.preview(arguments).json()["preview_digest"]
    first = control.commit(arguments, digest, key="k1").json()
    real, looks = ap.SubmitCampaignAdapter.already_committed, []

    def late(self, ctx, key):
        looks.append(key)
        return len(looks) > 1 and real(self, ctx, key)

    monkeypatch.setattr(ap.SubmitCampaignAdapter, "already_committed", late)
    later = ap._now() + timedelta(minutes=16)
    monkeypatch.setattr(ap, "_now", lambda: later)
    again = control.commit(arguments, digest, key="k1")
    assert again.status_code == 201 and again.json()["replayed"] is True
    assert again.json()["result"]["id"] == first["result"]["id"]


def test_the_idempotency_trim_never_touches_a_campaign_commit(tmp_path):
    """The row answers a re-send for as long as the host holds the submission open."""
    control = ControlWorld(tmp_path)
    arguments = control.args()
    digest = control.preview(arguments).json()["preview_digest"]
    first = control.commit(arguments, digest, key="k1").json()
    kept = "SELECT * FROM idempotency WHERE idempotency_key='k1'"
    (before,) = control.rows(kept)
    far = datetime.now(UTC) + timedelta(days=3650)
    backup = tmp_path / "backup"
    recovery.backup_state(control.env.state, backup, max_bytes=1 << 30)
    receipt = trim_idempotency(
        control.env.state, apply=True, backup=backup, now=far, max_backup_age=timedelta(days=4000)
    )
    assert receipt["status"] == "trimmed" and receipt["rows_committed"] == 0
    assert control.rows(kept) == [before]
    again = control.commit(arguments, digest, key="k1").json()
    assert again["replayed"] is True and again["result"] == first["result"]
    assert control.rows("SELECT count(*) FROM campaigns") == [(1,)]


# -- the stage retry -------------------------------------------------------------------------------


def test_an_unknown_stage_retry_is_held_and_settled(tmp_path):
    w = World(tmp_path, max_live_campaigns=2)
    w.run("r1", SCRIPT)
    answers = [TimeoutError(), (201, {"id": "cmp-retry"})]

    class Inner:
        def direct(self, spec, arguments, **kw):
            found = ControlToolExecutor(self, PROJECT)._send("POST", "/x", arguments, "k")[2]
            return found if isinstance(found, ToolOutcome) else ToolOutcome(output=found)

        def request(self, *args, **kw):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer[0], {}, answer[1]

    w.budget.layers = None
    gate = PolicyToolExecutor(Inner(), w.budget)
    spec = SimpleNamespace(name="tessera_rerun_campaign")
    arguments = {
        "campaign_id": "cmp-1",
        "stage_keys": ["train"],
        "budget_cap_cents": 80,
        "reason": "The machine was lost.",
    }
    first = gate.direct(spec, arguments, idempotency_key="k1", run_id="r1")
    assert classify_outcome(first) == "unknown"
    assert w.budget.compute_charged() == (160, 160) and w.budget.live_campaigns() == 2
    second = gate.direct(spec, arguments, idempotency_key="k2", run_id="r1")
    assert second.refusal.code == "submission_outcome_unknown"
    done = gate.direct(spec, arguments, idempotency_key="k1", run_id="r1")
    assert done.refusal is None and w.budget.compute_charged() == (160, 160)
    assert w.budget.proposals.by_campaign("cmp-retry")["state"] == "submitted"
    assert w.h.store.open_commit_intents() == []


def test_one_specification_has_one_digest(tmp_path):
    control = ControlWorld(tmp_path)
    arguments = control.args()
    server = control.commit(
        arguments, control.preview(arguments).json()["preview_digest"], key="k"
    ).json()["result"]["spec_digest"]
    assert submission_spec_sha256(arguments) == server
    reordered = {"spec": dict(reversed(list(arguments["spec"].items())))}
    assert submission_spec_sha256(reordered) == server
    assert submission_spec_sha256({}) is None


# -- the host store ----------------------------------------------------------

NEW_TABLES = ("agent_deliveries", "agent_run_parking", "agent_commit_intents", "agent_health")


def _v1(tmp_path):
    """A version 1 store with a finished run, an open run and the supervisor's wakes."""
    from tessera_agent.agent_supervisor import HostBook

    h = Harness(tmp_path)
    loop = h.loop([{"text": "done"}])
    loop.start("done", "g", allowlist=["stop"], limits=limits())
    asking = [{"tool_calls": [{"name": "ask_owner", "arguments": {"question": "Which?"}}]}]
    h.loop(asking).start("open", "g", allowlist=["ask_owner"], limits=limits())
    book = HostBook(h.store)
    book.add_wake(AGENT, "schedule", None, 1.0)
    book.claim(AGENT, 2.0, lambda run_id: False)
    book.add_wake(AGENT, "owner_message", {"text": "hi"}, 3.0)
    for table in NEW_TABLES:
        h.store.db.execute(f"DROP TABLE {table}")
    h.store.db.execute("PRAGMA user_version=1")
    h.store.db.commit()
    before = _dump(h.store.db)
    h.store.close()
    return h, before


def _dump(db):
    names = [
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    return {
        name: [tuple(row) for row in db.execute(f"SELECT * FROM {name}")]
        for name in names
        if name not in NEW_TABLES
    }


def test_a_version_1_store_is_upgraded_with_its_rows(tmp_path):
    h, before = _v1(tmp_path)
    assert len(before["agent_host_wakes"]) == 2 and before["agent_run_events"]
    for _ in range(2):  # opening again changes nothing
        store = ReasoningStore(tmp_path / "state")
        assert store.db.execute("PRAGMA user_version").fetchone()[0] == SIDECAR_SCHEMA_VERSION == 2
        assert _dump(store.db) == before
        assert store.parked_runs() == [] and store.open_commit_intents() == []
        store.close()
    h.store = ReasoningStore(tmp_path / "state")
    h.log = type(h.log)(h.store)
    assert fold(h.log, "open", h.log.verify("open")).state == "waiting_owner"
    h.store.close()


def test_a_failed_upgrade_leaves_version_1(tmp_path, monkeypatch):
    _, before = _v1(tmp_path)
    monkeypatch.setattr(
        "tessera_agent.remote_reasoning_store.RUN_RECOVERY_TABLES",
        (*RUN_RECOVERY_TABLES, "CREATE TABLE broken ("),
    )
    with pytest.raises(sqlite3.OperationalError):
        ReasoningStore(tmp_path / "state")
    db = sqlite3.connect(tmp_path / "state" / "reasoning.sqlite3")
    assert db.execute("PRAGMA user_version").fetchone()[0] == 1
    assert _dump(db) == before
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_deliveries'").fetchall()
    db.close()


@pytest.fixture
def store(tmp_path):
    found = ReasoningStore(tmp_path / "store")
    yield found
    found.close()


def test_a_delivery_is_leased_retried_and_dead_lettered(store):
    first = store.enqueue_delivery("a", "wake-1", {"reason": "schedule"}, 1.0)
    assert store.enqueue_delivery("a", "wake-1", {"reason": "other"}, 2.0) == first
    assert first["state"] == "queued" and first["payload"] == {"reason": "schedule"}
    found = store.claim_delivery("a", "run-1", 10.0, 60.0)
    assert (found["state"], found["run_id"], found["attempt_count"]) == ("claimed", "run-1", 1)
    assert found["lease_expires_at"] == 70.0
    assert store.claim_delivery("a", "run-2", 69.0, 60.0) is None
    store.renew_delivery(found["delivery_id"], "run-1", 60.0, 60.0)
    assert store.claim_delivery("a", "run-2", 100.0, 60.0) is None
    taken = store.claim_delivery("a", "run-2", 120.0, 60.0)
    assert (taken["run_id"], taken["attempt_count"]) == ("run-2", 2)
    with pytest.raises(ValueError, match="delivery_not_claimed"):
        store.finish_delivery(found["delivery_id"], "run-1", 121.0)
    failed = store.fail_delivery(
        taken["delivery_id"], "run-2", 130.0, error="provider_down", max_attempts=3,
        committed_summary="Submitted cmp-1.", commits=["cmp-1"],
    )  # fmt: skip
    assert failed["state"] == "queued" and failed["run_id"] is None
    last = store.claim_delivery("a", "run-3", 140.0, 60.0)
    assert last["prior_commits"] == ["cmp-1"] and last["committed_summary"] == "Submitted cmp-1."
    dead = store.fail_delivery(
        last["delivery_id"], "run-3", 150.0, error="x", max_attempts=3, commits=["cmp-2"]
    )
    assert dead["state"] == "dead_letter" and dead["prior_commits"] == ["cmp-1", "cmp-2"]
    assert dead["committed_summary"] == "Submitted cmp-1."
    assert store.claim_delivery("a", "run-4", 1e9, 60.0) is None
    store.enqueue_delivery("a", "wake-2", {}, 151.0)
    done = store.claim_delivery("a", "run-5", 152.0, 60.0)
    assert store.finish_delivery(done["delivery_id"], "run-5", 153.0)["state"] == "done"
    assert [d["message_key"] for d in store.deliveries("a", "done")] == ["wake-2"]


def test_a_parked_run_keeps_its_first_time_and_retry_count(store):
    for state in ("waiting_outcome", "waiting_signals", "waiting_provider", "waiting_ledger"):
        store.park_run(state, state, reason=None, now=5.0)
    assert len(store.parked_runs()) == 4
    store.park_run(
        "waiting_provider", "waiting_provider", reason="overloaded", now=9.0,
        next_retry_at=20.0, provider_retry_count=2,
    )  # fmt: skip
    found = store.parked_run("waiting_provider")
    assert (found["parked_since"], found["next_retry_at"]) == (5.0, 20.0)
    assert found["provider_retry_count"] == 2 and found["parked_reason"] == "overloaded"
    store.unpark_run("waiting_provider", 21.0)
    found = store.parked_run("waiting_provider")
    assert found["parked_state"] is None and found["provider_retry_count"] == 2
    assert [p["run_id"] for p in store.parked_runs("waiting_ledger")] == ["waiting_ledger"]
    with pytest.raises(ValueError):
        store.park_run("r", "waiting_owner", reason=None, now=1.0)
    with pytest.raises(sqlite3.IntegrityError):
        store.db.execute("UPDATE agent_run_parking SET parked_state='elsewhere'")


def test_an_intent_resolves_once_and_reopens_only_after_a_refusal(store):
    def opened(now):
        return store.open_commit_intent("k", project_id="p", tool_name="t", now=now)

    assert opened(1.0) is True and opened(2.0) is False
    assert store.resolve_commit_intent("k", "definitely_refused", 3.0) is True
    assert store.resolve_commit_intent("k", "succeeded", 4.0) is False
    assert opened(5.0) is True and store.commit_intent("k")["resolution"] is None
    assert store.resolve_commit_intent("k", "succeeded", 6.0) is True
    assert opened(7.0) is False and store.commit_intent("k")["resolution"] == "succeeded"


def test_health_counts_failures_and_a_success_does_not_lift_a_quarantine(store):
    assert store.agent_health("a")["consecutive_failures"] == 0
    store.record_agent_failure("a", "provider_down", 1.0)
    assert store.record_agent_failure("a", "provider_down", 2.0)["consecutive_failures"] == 2
    store.quarantine_agent("a", "too many failures", 3.0)
    store.quarantine_agent("a", "again", 4.0)
    found = store.record_agent_success("a", 5.0)
    assert found["consecutive_failures"] == 0
    assert (found["quarantined_at"], found["quarantine_reason"]) == (3.0, "too many failures")
    assert store.release_quarantine("a")["quarantined_at"] is None


# -- a crash, then a long outage of the host -------------------------------------------------------


def test_a_submit_cut_off_by_a_crash_is_settled_before_the_time_limit_ends_the_run(tmp_path):
    w = World(tmp_path)
    w.h.control.crash_after_commit = True
    with pytest.raises(SystemExit):
        w.run("r1", SCRIPT, max_duration_seconds=600)
    w.h.clock.now += 86_400  # the host was down all day
    out = w.loop(SCRIPT).run("r1")
    assert (out.state, out.code) == ("failed", "wall_clock")
    assert w.h.control.effects == 1 and len(w.wire.keys) == 1
    (proposal,) = w.budget.proposals.list(agent=AGENT)
    assert (proposal["state"], proposal["campaign_id"]) == ("submitted", "cmp-1")
    assert w.h.store.open_commit_intents() == [] and w.h.log.open_intents("r1") == []
    assert w.replays("r1") == len(w.h.events("r1"))


def test_a_stop_still_comes_before_settling_after_an_outage(tmp_path):
    w = World(tmp_path)
    w.h.control.crash_after_commit = True
    with pytest.raises(SystemExit):
        w.run("r1", SCRIPT, max_duration_seconds=600)
    sent = len(w.wire.sent)
    w.h.clock.now += 86_400
    w.loop(SCRIPT).stop("r1")
    assert w.loop(SCRIPT).run("r1").code == "run_stopped" and len(w.wire.sent) == sent


class Dying:
    """A transport whose next matching request lands and takes the host with it."""

    def __init__(self, wire):
        self.wire, self.dies = wire, True

    def request(self, method, path, body, key, headers=None):
        found = self.wire.request(method, path, body, key, headers)
        if self.dies and method != "GET" and path.endswith(self.wire.match):
            self.dies = False
            raise SystemExit("host died")
        return found


@pytest.mark.parametrize("policy", [True, False])
def test_a_direct_call_cut_off_by_a_crash_is_asked_for_not_refused(tmp_path, policy):
    w = World(tmp_path, match="/observations", policy=policy)
    (w.executor.inner if policy else w.executor).transport = Dying(w.wire)
    with pytest.raises(SystemExit):
        w.run("r1", OBSERVING, tools=ALL_TOOLS, max_duration_seconds=600)
    (held,) = w.h.store.open_commit_intents(run_id="r1")
    assert (held["tool_name"], held["call_id"]) == (OBSERVE, "o")
    assert {held["idempotency_key"]} == w.wire.keys
    # Known to a later run and to the log of a stopped one, though nothing was logged.
    assert [(c["tool"], c["outcome"]) for c in w.h.log.committed_effects("r1")] == [
        (OBSERVE, "unknown")
    ]
    w.h.clock.now += 86_400
    w.wire.faults = [(401, {"detail": "expired token"})] * 3
    assert w.loop(OBSERVING).run("r1").state == "waiting_outcome"
    assert w.refusals("r1") == []
    out = w.loop(OBSERVING).run("r1")
    assert out.code == "wall_clock"  # settled first, then ended by its time limit
    assert len(w.wire.keys) == 1 and w.refusals("r1") == []
    assert w.h.store.open_commit_intents() == []
    assert w.replays("r1") == len(w.h.events("r1"))


def test_a_stopped_run_lists_the_direct_call_a_crash_left_open(tmp_path):
    w = World(tmp_path, match="/observations")
    w.executor.inner.transport = Dying(w.wire)
    with pytest.raises(SystemExit):
        w.run("r1", OBSERVING, tools=ALL_TOOLS)
    w.loop(OBSERVING).stop("r1")
    assert w.loop(OBSERVING).run("r1").state == "stopped"
    guard = next(e for e in w.h.events("r1") if e["kind"] == "guard")
    (held,) = w.h.log.body(guard["body_sha256"])["observed"]["unresolved_commits"]
    assert held["call_id"] == "o" and {held["idempotency_key"]} == w.wire.keys
    assert w.replays("r1") == len(w.h.events("r1"))


def test_a_stage_retry_cut_off_by_a_crash_is_sent_again_without_the_duplicate_check(tmp_path):
    """The first send started the very retry that the duplicate check would refuse it for."""
    w = World(tmp_path, match="/observations")
    w.executor.inner.transport = Dying(w.wire)
    checks = []

    class Retrying(AgentLoop):
        def _retry_under_way(self, st, toolset, call):
            checks.append(call["id"])
            return None if len(checks) == 1 else ToolOutcome(refusal=Refusal("in_place", "no"))

    def loop():
        found = w.loop(OBSERVING)
        found.__class__ = Retrying
        return found

    with pytest.raises(SystemExit):
        loop().start("r1", "g", allowlist=ALL_TOOLS, limits=limits())
    assert loop().run("r1").state == "completed"
    assert checks == ["o"] and w.refusals("r1") == []


def test_the_policy_takes_over_the_loops_record_of_a_call_it_has_not_seen(store):
    common = {"project_id": "p", "tool_name": "t"}
    assert store.open_commit_intent("k", now=1.0, call_id="c", **common) is True
    policy = {"proposal_id": "prop-1", "cost_cents": 80, "detail": {"cap": 80}}
    assert store.open_commit_intent("k", now=2.0, **common, **policy) is True
    held = store.commit_intent("k")
    assert (held["call_id"], held["cost_cents"], held["detail"]) == ("c", 80, {"cap": 80})
    assert store.open_commit_intent("k", now=3.0, **common, **policy) is False  # a re-send


def test_a_refusal_without_a_code_settles_no_resend():
    def answered(status, code):
        return ToolOutcome(refusal=Refusal(code, "no"), http_status=status, certainty=certainty)

    certainty = "definitely_not_sent"
    assert not settles(answered(422, "invalid")) and not settles(answered(404, "invalid"))
    certainty = "definitely_refused"
    assert settles(answered(404, "not_found")) and not settles(answered(401, "forbidden"))


# -- calls that ended runs left open ---------------------------------------------------------------


@pytest.fixture
def rig(tmp_path):
    from agent_host_support import TOOLS, HostRig

    class Rig(HostRig):
        def restart(self):
            super().restart()
            self.loop.sleep = lambda seconds: None
            # The stub control plane serves no concurrency limits.
            self.hosted[AGENT].budget.layers = None

    return Rig(tmp_path, tools=[*TOOLS, SUBMIT, OBSERVE])


def _lose(rig, suffix, landed):
    """No answer to requests ending in ``suffix`` until the returned switch is cleared."""
    request, lost, keys = rig.control.request, [True], []

    def wire(method, path, body, key, headers=None):
        if path.endswith(suffix):
            keys.append(key)
            if lost:
                if landed:
                    request(method, path, body, key, headers)
                raise TimeoutError("timed out")
        return request(method, path, body, key, headers)

    rig.control.request = wire
    return lost, keys


def _stopped_with_an_open_submit(rig, landed):
    rig.say()
    rig.plays({"tool_calls": [submit()]}, {"text": "never"})
    lost, keys = _lose(rig, "/commit", landed)
    assert rig.tick() == "waiting_outcome"
    rig.loop.stop(rig.runs()[-1])
    rig.tick()
    assert rig.log.last_state(rig.runs()[-1])["state"] == "stopped"
    lost.clear()
    return keys


@pytest.mark.parametrize("landed", [True, False])
def test_the_host_settles_the_submit_of_a_stopped_run(rig, landed):
    keys = _stopped_with_an_open_submit(rig, landed)
    budget, sent = rig.hosted[AGENT].budget, len(keys)
    for _ in range(5):
        rig.tick(60)
    # While its preview may be valid a re-send could create the campaign: nothing is sent yet.
    assert len(keys) == sent and budget.live_campaigns() == 1

    rig.control.expire_all()  # as the control plane sees it by then
    rig.tick(16 * 60)
    assert len(keys) == sent + 1 and len(set(keys)) == 1
    assert rig.store.open_commit_intents() == []
    assert rig.store.commit_intent(keys[0])["resolution"] == (
        "succeeded" if landed else "definitely_refused"
    )
    assert rig.control.effects == budget.live_campaigns() == int(landed)
    assert budget.compute_charged()[0] == (80 if landed else 0)
    assert any("settled" in line for line in rig.printed)
    rig.tick(120)
    assert len(keys) == sent + 1  # asked no more


def test_the_host_keeps_asking_until_the_answer_is_definite(rig):
    keys = _stopped_with_an_open_submit(rig, landed=True)
    lost, _ = _lose(rig, "/commit", landed=False)
    rig.tick(17 * 60)
    rig.restart()
    rig.tick(60)
    assert rig.hosted[AGENT].budget.live_campaigns() == 1 and rig.control.effects == 1
    lost.clear()
    rig.tick(60)
    assert rig.store.open_commit_intents() == [] and len(set(keys)) == 1
    assert rig.hosted[AGENT].budget.proposals.list(agent=AGENT)[0]["campaign_id"] == "cmp-1"


def test_an_unavailable_tool_does_not_settle_the_submit_of_an_ended_run(rig):
    keys = _stopped_with_an_open_submit(rig, landed=True)
    request, answers = rig.control.request, [True]

    def unmounted(method, path, body, key, headers=None):
        if path.endswith("/commit") and answers:
            return 409, {}, {"detail": "Not mounted.", "code": "tool_unavailable"}
        return request(method, path, body, key, headers)

    rig.control.request = unmounted
    rig.tick(17 * 60)
    (held,) = rig.store.open_commit_intents()
    assert held["idempotency_key"] == keys[0] and rig.hosted[AGENT].budget.live_campaigns() == 1
    answers.clear()
    rig.tick(120)
    assert rig.store.commit_intent(keys[0])["resolution"] == "succeeded"
    assert rig.hosted[AGENT].budget.live_campaigns() == rig.control.effects == 1


def test_nothing_is_asked_for_while_the_agent_is_killed(rig):
    keys = _stopped_with_an_open_submit(rig, landed=True)
    sent = len(keys)
    rig.marker.touch()
    rig.tick(3600)
    assert len(keys) == sent
    rig.marker.unlink()
    rig.tick(60)
    assert len(keys) == sent + 1 and rig.store.open_commit_intents() == []


def test_the_host_settles_the_submit_of_a_quarantined_run(rig):
    rig.say()
    rig.plays({"tool_calls": [submit()]}, {"text": "never"})
    lost, keys = _lose(rig, "/commit", landed=True)
    assert rig.tick() == "waiting_outcome"
    run_id = rig.runs()[-1]
    db = rig.store.db
    db.execute("DROP TRIGGER IF EXISTS agent_run_events_no_update")
    db.execute("UPDATE agent_run_events SET cost_cents=99 WHERE run_id=? AND seq=2", (run_id,))
    db.commit()
    for _ in range(3):
        assert rig.tick() == "tick_failed"
    lost.clear()
    rig.plays({"text": "Noted."})
    rig.tick(17 * 60)
    assert rig.store.open_commit_intents() == [] and rig.control.effects == 1
    assert rig.hosted[AGENT].budget.proposals.list(agent=AGENT)[0]["campaign_id"] == "cmp-1"


@pytest.mark.parametrize("landed", [True, False], ids=["answer-lost", "never-arrived"])
def test_the_run_after_a_quarantined_one_cannot_send_its_open_submit_again(rig, landed):
    rig.say()
    rig.plays({"tool_calls": [submit()]}, {"text": "never"})
    lost, keys = _lose(rig, "/commit", landed)
    assert rig.tick() == "waiting_outcome"
    run_id, sent = rig.runs()[-1], len(keys)
    (held,) = rig.store.open_commit_intents()
    assert held["run_id"] == run_id and held["cost_cents"] == 80 and held["spec_sha256"]
    db = rig.store.db
    db.execute("DROP TRIGGER IF EXISTS agent_run_events_no_update")
    db.execute("UPDATE agent_run_events SET cost_cents=99 WHERE run_id=? AND seq=2", (run_id,))
    db.commit()
    for _ in range(3):
        assert rig.tick() == "tick_failed"
    assert rig.book.quarantined(run_id)
    lost.clear()  # the control plane would accept a second submission now
    rig.restart()
    budget, effects = rig.hosted[AGENT].budget, rig.control.effects
    # Room for both: only the open submission can refuse the second one.
    budget.policy = replace(
        budget.policy,
        max_live_campaigns=9,
        compute_cents_per_day=9_000,
        compute_cents_per_week=9_000,
    )

    rig.say("Go on.")
    rig.plays({"tool_calls": [submit()]}, {"text": "Refused."})
    rig.tick()
    fresh = rig.runs()[-1]
    assert fresh != run_id and rig.log.last_state(fresh)["state"] == "completed"
    refused = [e["refusal_code"] for e in rig.log.events(fresh) if e["kind"] == "refusal"]
    assert refused == ["submission_outcome_unknown"]
    assert len(keys) == sent and set(keys) == {held["idempotency_key"]}
    assert rig.control.effects == effects == int(landed)
    assert rig.store.open_commit_intents() == [held]
    assert budget.compute_charged() == (80, 80) and budget.live_campaigns() == 1


def test_a_labelled_run_is_refused_every_submit_whichever_reason_it_is_given(rig):
    rig.say()
    rig.plays({"tool_calls": [submit()]}, {"text": "never"})
    lost, keys = _lose(rig, "/commit", landed=False)
    assert rig.tick() == "waiting_outcome"
    run_id = rig.runs()[-1]
    db = rig.store.db
    db.execute("DROP TRIGGER IF EXISTS agent_run_events_no_update")
    db.execute("UPDATE agent_run_events SET cost_cents=99 WHERE run_id=? AND seq=2", (run_id,))
    db.commit()
    for _ in range(3):
        assert rig.tick() == "tick_failed"
    lost.clear()
    rig.restart()
    other = submit()
    other["arguments"]["spec"]["name"] = "Another campaign"
    requests, sent = len(rig.control.requests), len(keys)
    rig.say("Go on.")
    rig.plays({"tool_calls": [submit()]}, {"tool_calls": [other]}, {"text": "Refused."})
    rig.tick()
    fresh = rig.runs()[-1]
    assert rig.log.run_taint(fresh) == {MALFORMED_LABEL}  # the altered log's labels are unknown
    refused = [e for e in rig.log.events(fresh) if e["kind"] == "refusal"]
    codes = [(e["refusal_code"], e["phase"]) for e in refused]
    assert codes == [("submission_outcome_unknown", "resolve"), ("tainted_run", "resolve")]
    # Not even a preview was asked for, and the log replays to the same refusals.
    asked = [str(request) for request in rig.control.requests[requests:]]
    assert not any("/preview" in request or "/commit" in request for request in asked)
    assert len(keys) == sent and rig.control.effects == 0
    assert replay(rig.store, fresh, rig.hosted[AGENT].loop.registry).rows > 0


def test_a_kill_of_a_run_with_an_open_submit_keeps_the_submit_open_and_charged(rig):
    rig.say()
    rig.plays({"tool_calls": [submit()]}, {"text": "never"})
    lost, keys = _lose(rig, "/commit", landed=True)
    assert rig.tick() == "waiting_outcome"
    run_id, sent = rig.runs()[-1], len(keys)
    (held,) = rig.store.open_commit_intents()
    lost.clear()
    rig.marker.touch()
    assert rig.tick() == "killed"
    last = rig.log.last_state(run_id)
    assert (last["state"], last["code"]) == ("killed", "killed")
    for restart in (False, True):
        if restart:
            rig.restart()
            rig.tick()
        assert rig.store.open_commit_intents() == [held] and held["run_id"] == run_id
        assert rig.store.commit_intent(keys[0])["resolution"] is None
        budget = rig.hosted[AGENT].budget
        assert budget.compute_charged() == (80, 80) and budget.live_campaigns() == 1
    guard = next(e for e in rig.log.events(run_id) if e["kind"] == "guard")
    (listed,) = rig.log.body(guard["body_sha256"])["observed"]["unresolved_commits"]
    assert listed["idempotency_key"] == held["idempotency_key"] == keys[0]
    (effect,) = rig.log.committed_effects(run_id)
    assert (effect["tool"], effect["outcome"]) == (SUBMIT, "unknown")
    assert len(keys) == sent  # nothing is sent for a killed agent


@pytest.mark.parametrize("landed", [True, False], ids=["answer-lost", "never-arrived"])
@pytest.mark.parametrize("killed", [False, True], ids=["stopped", "killed"])
def test_a_direct_call_of_an_ended_run_is_never_sent_again(rig, landed, killed):
    rig.say()
    rig.plays(*OBSERVING)
    lost, keys = _lose(rig, "/observations", landed)
    assert rig.tick() == "waiting_outcome"
    run_id, sent, effects = rig.runs()[-1], len(keys), rig.control.effects
    if killed:
        rig.marker.touch()
    else:
        rig.loop.stop(run_id)
    lost.clear()  # the control plane answers again: whatever is sent now takes effect
    rig.tick()
    assert rig.log.last_state(run_id)["state"] == ("killed" if killed else "stopped")
    if killed:
        rig.marker.unlink()
    for _ in range(3):
        rig.tick(3600)
    rig.restart()
    rig.tick(3600)
    assert len(keys) == sent and rig.control.effects == effects

    (held,) = rig.store.open_commit_intents()  # open, and visible in the run's log
    assert (held["run_id"], held["idempotency_key"]) == (run_id, keys[0])
    guard = next(e for e in rig.log.events(run_id) if e["kind"] == "guard")
    (listed,) = rig.log.body(guard["body_sha256"])["observed"]["unresolved_commits"]
    assert listed["idempotency_key"] == keys[0]
    budget = rig.hosted[AGENT].budget
    assert (budget.live_campaigns(), budget.compute_charged()) == (0, (0, 0))
    told = [line for line in rig.printed if keys[0] in line]
    assert len(told) == 2 and all("not sent again" in line for line in told)  # once per process


def test_a_stage_retry_of_a_stopped_run_is_not_sent_again_and_keeps_its_hold(rig):
    rig.campaign("camp-1", "failed")
    rig.say()
    arguments = {
        "campaign_id": "camp-1",
        "stage_keys": ["train"],
        "budget_cap_cents": 80,
        "reason": "The machine was lost.",
    }
    budget, sent = rig.hosted[AGENT].budget, []
    day = budget.compute_charged()[0]

    class Lost:
        def direct(self, spec, arguments, **kw):
            sent.append(kw["idempotency_key"])
            return ToolOutcome(refusal=Refusal("transport_failed", "no"), certainty="unknown")

    gate = PolicyToolExecutor(Lost(), budget)
    rig.plays({"text": "Done."})
    rig.tick()
    spec = SimpleNamespace(name="tessera_rerun_campaign")
    gate.direct(spec, arguments, idempotency_key="k1", run_id=rig.runs()[-1])
    for _ in range(3):
        rig.tick(600)
    assert sent == ["k1"] and rig.control.tries("/rerun") == 0
    # The failed campaign itself is no longer live: the one held place is the retry's.
    assert budget.compute_charged()[0] == day + 80 and budget.live_campaigns() == 1
    rig.tick(8 * 86_400)
    assert budget.compute_charged() == (0, 0) and budget.live_campaigns() == 1


# -- a re-send beside its own first request --------------------------------------------------------


def test_a_resend_beside_its_first_request_is_told_to_ask_again(tmp_path, monkeypatch):
    """The first request bound the preview and is still at work when the preview expires."""
    control = ControlWorld(tmp_path)
    arguments = control.args()
    digest = control.preview(arguments).json()["preview_digest"]
    real, answers = ap.SubmitCampaignAdapter.commit, []
    began = ap._now()

    def slow(self, ctx, args, key):
        if not answers:
            monkeypatch.setattr(ap, "_now", lambda: began + timedelta(minutes=16))
            answers.append(None)
            control.preview(control.args(budget_cap_cents=9))  # its purge keeps the binding
            answers.append(control.commit(arguments, digest, key="k1"))
        return real(self, ctx, args, key)

    monkeypatch.setattr(ap.SubmitCampaignAdapter, "commit", slow)
    first = control.commit(arguments, digest, key="k1")
    assert first.status_code == 201
    busy = answers[1]
    assert (busy.status_code, busy.json()["code"]) == (503, "commit_in_progress")
    assert _certainty((busy.status_code, busy.json())) == "unknown"  # the host keeps its key
    again = control.commit(arguments, digest, key="k1")
    assert again.json()["replayed"] and again.json()["result"] == first.json()["result"]
    assert control.rows("SELECT count(*) FROM campaigns") == [(1,)]


def test_a_request_that_died_with_the_server_does_not_block_its_key_for_ever(tmp_path, monkeypatch):
    control = ControlWorld(tmp_path)
    arguments = control.args()
    digest = control.preview(arguments).json()["preview_digest"]
    db = sqlite3.connect(control.db)
    db.execute("UPDATE agent_tool_previews SET committed_key='k1'")
    db.commit()
    db.close()
    began = ap._now()
    for minutes, status, code in ((16, 503, "commit_in_progress"), (26, 409, "preview_expired")):
        monkeypatch.setattr(ap, "_now", lambda m=minutes: began + timedelta(minutes=m))
        found = control.commit(arguments, digest, key="k1")
        assert (found.status_code, found.json()["code"]) == (status, code)

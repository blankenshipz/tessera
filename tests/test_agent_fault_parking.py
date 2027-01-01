"""An outage outside a run parks it instead of ending it: the model provider, the stop and kill
signals and the spend ledger. A kill wins over every parked state, a pause waits for the owner, a
cut-off answer is never a finished one, and a run that repeats itself ends with a handoff.
Scripted models and local stores; nothing here waits for real or uses the network."""

from __future__ import annotations

import pytest
from agent_loop_support import ALL_TOOLS, PROJECT, Harness, limits, read, submit
from campaign_fixture import Env
from fastapi.testclient import TestClient
from test_agent_loop_control import _agent, _auth
from test_agent_loop_reasoning import MODEL, FakeTransport, profile

from tessera_agent.agent_loop import (
    PROVIDER_MAX_ATTEMPTS,
    SIGNAL_RETRY_SECONDS,
    AgentLoop,
    CombinedSignals,
    ControlSignals,
    ControlToolExecutor,
    FakeProvider,
    LocalSignals,
    ProviderError,
    SignalView,
    fold,
    replay,
)
from tessera_agent.agent_loop_anthropic import AnthropicLoopProvider
from tessera_agent.agent_supervisor import harness_code
from tessera_agent.anthropic_messages import COUNT_URL, AnthropicMessagesReasoning, EgressRefused
from tessera_agent.model_spend_client import SpendLedger
from tessera_control.api import create_app

LIMITED = {"sent": False, "retryable": True}


class Flaky(FakeProvider):
    """Raises the queued faults before it plays its script."""

    def __init__(self, script, subtasks=None):
        super().__init__(script, subtasks)
        self.faults: list[BaseException] = []
        self.asked = 0

    def step(self, messages, tools):
        self.asked += 1
        if self.faults:
            raise self.faults.pop(0)
        return super().step(messages, tools)


class Signals:
    """The local signals, unreadable for the next ``down`` polls, with an optional pause."""

    def __init__(self, inner):
        self.inner, self.down, self.polls = inner, 0, 0
        self.pause = self.level = None

    def poll(self, run_id):
        self.polls += 1
        found = self.inner.poll(run_id)
        lost, self.down = self.down > 0, max(self.down - 1, 0)
        return SignalView(
            stop=found.stop,
            kill=found.kill,
            answers=found.answers,
            unavailable=lost,
            pause=self.pause,
            involvement_level=self.level,
        )

    def ask(self, *args):
        return self.inner.ask(*args)


class Spend:
    """The synthetic ledger's routes; ``down`` answers nothing, ``deny`` refuses with a code."""

    def __init__(self, inner):
        self.inner, self.down, self.deny = inner, False, None

    def call(self, method, path, body=None, key=None):
        if self.down:
            raise ConnectionRefusedError("refused")
        if self.deny and path == "/model-spend/reservations":
            return {"allowed": False, "code": self.deny}
        return self.inner.call(method, path, body, key=key)


class World:
    """One run whose provider, signals and ledger can fail. Waiting moves the clock."""

    def __init__(self, tmp_path, script, **overrides):
        self.h = Harness(tmp_path)
        self.provider = Flaky(script)
        self.signals = Signals(LocalSignals(self.h.log, self.h.marker))
        self.spend = Spend(self.h.spend)
        self.slept: list[float] = []
        self.limits = limits(**overrides)

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.h.clock.now += seconds

    def loop(self, signals=None):
        return AgentLoop(
            store=self.h.store,
            registry=self.h.registry,
            provider=self.provider,
            executor=ControlToolExecutor(self.h.control, PROJECT),
            ledger=SpendLedger(self.spend, PROJECT, "fake", "fake-scripted"),
            signals=signals or self.signals,
            project_id=PROJECT,
            clock=self.h.clock,
            sleep=self.sleep,
            jitter=lambda: 0.0,
        )

    def start(self, **kw):
        return self.loop(**kw).start("r1", "Goal.", allowlist=ALL_TOOLS, limits=self.limits)

    def run(self, **kw):
        """The same run, driven again as by a restarted host."""
        return self.loop(**kw).run("r1")

    def kill(self):
        self.h.marker.touch()

    @property
    def rows(self):
        return self.h.events("r1")

    def notes(self, kind):
        found = [self.h.log.body(e["body_sha256"]) for e in self.rows if e["kind"] == "note"]
        return [note for note in found if note.get("type") == kind]

    def states(self):
        return [(e["state"], e["code"]) for e in self.rows if e["kind"] == "state"]

    def parked(self):
        return self.h.store.parked_run("r1")

    def reservations(self):
        return [r["status"] for r in self.h.spend.reservations.values()]

    def replays(self):
        assert replay(self.h.store, "r1", self.h.registry).rows == len(self.rows)


# -- the model provider -------------------------------------------------------------------------


def test_a_short_rate_limit_is_waited_out_in_the_same_run(tmp_path):
    w = World(tmp_path, [{"text": "Done."}])
    w.provider.faults = [ProviderError("model_rate_limited", retry_after=5.0, **LIMITED)]
    out = w.start()
    assert (out.state, out.final_text) == ("completed", "Done.")
    assert w.slept == [5.0] and w.provider.asked == 2
    (fault,) = w.notes("provider_fault")
    assert (fault["retry_after"], fault["billing"]) == (5.0, "unbilled")
    assert w.reservations() == ["released", "settled"] and out.spent_cents == 1
    assert w.states() == [("running", None), ("completed", None)]
    w.replays()


def test_a_long_wait_parks_until_the_provider_may_be_asked_again(tmp_path):
    w = World(tmp_path, [{"text": "Done."}])
    w.provider.faults = [ProviderError("model_rate_limited", retry_after=600.0, **LIMITED)]
    began = w.h.clock.now
    out = w.start()
    assert (out.state, out.code) == ("waiting_provider", "model_rate_limited")
    parked, rows = w.parked(), len(w.rows)
    assert (parked["parked_state"], parked["parked_since"]) == ("waiting_provider", began)
    assert parked["next_retry_at"] == began + 600 and parked["provider_retry_count"] == 1
    w.h.clock.now += 599
    assert w.run().state == "waiting_provider"
    assert w.provider.asked == 1 and len(w.rows) == rows  # no early call, no new row
    w.h.clock.now += 1
    assert w.run().state == "completed" and w.provider.asked == 2
    assert w.slept == [] and w.parked()["parked_state"] is None
    w.replays()


def test_a_wait_for_the_provider_is_not_run_time(tmp_path):
    w = World(tmp_path, [{"text": "Done."}], max_duration_seconds=60)
    w.provider.faults = [ProviderError("model_rate_limited", retry_after=3600.0, **LIMITED)]
    assert w.start().state == "waiting_provider"
    w.h.clock.now += 3600
    assert w.run().state == "completed"


def test_repeated_faults_wait_longer_then_park_then_end(tmp_path):
    w = World(tmp_path, [{"text": "never"}])
    w.provider.faults = [ProviderError("model_call_failed", **LIMITED) for _ in range(20)]
    out = w.start()
    assert w.slept == [1.5, 3.0, 6.0, 12.0] and out.state == "waiting_provider"
    for _ in range(20):
        if out.state != "waiting_provider":
            break
        w.h.clock.now = w.parked()["next_retry_at"]
        out = w.run()
    assert (out.state, out.code) == ("failed", "provider_retries_exhausted")
    assert w.provider.asked == PROVIDER_MAX_ATTEMPTS
    assert harness_code(out.state, out.code) == "provider_unavailable"
    assert set(w.reservations()) == {"released"} and w.parked()["parked_state"] is None
    w.replays()


def test_only_an_unbilled_call_gives_its_reservation_back(tmp_path):
    w = World(tmp_path, [{"text": "Done.", "worst_case_cents": 7}])
    w.provider.faults = [
        ProviderError("model_call_failed", sent=True, retryable=True),
        ProviderError("model_rate_limited", **LIMITED),
    ]
    out = w.start()
    assert out.state == "completed"
    assert w.reservations() == ["reserved", "released", "settled"]
    assert [n["billing"] for n in w.notes("provider_fault")] == ["unknown", "unbilled"]
    assert out.spent_cents == 7 + 1  # the uncertain call counts at its worst case
    w.replays()


def test_a_call_lost_with_the_process_is_made_again_and_charged(tmp_path):
    w = World(tmp_path, [{"text": "Done.", "worst_case_cents": 7}])
    w.provider.faults = [SystemExit("host died")]
    with pytest.raises(SystemExit):
        w.start()
    out = w.run()
    assert out.state == "completed" and out.spent_cents == 7 + 1
    (note,) = w.notes("model_call_repeated")
    assert note["billing"] == "unknown" and w.reservations() == ["reserved", "settled"]
    w.replays()


class Http(FakeTransport):
    """Answers model requests with the queued ``(status, headers, body)`` first."""

    def __init__(self, faults, at_count=False):
        super().__init__([[{"type": "text", "text": "Done."}]])
        self.faults, self.at_count, self.requests = list(faults), at_count, 0

    def post_json(self, url, headers, body, *, timeout=None):
        if (url == COUNT_URL) == self.at_count and self.faults:
            self.requests += 1
            fault = self.faults.pop(0)
            if isinstance(fault, Exception):
                raise fault
            return fault
        return super().post_json(url, headers, body, timeout=timeout)


def _anthropic(tmp_path, w, faults, **kw):
    directory = tmp_path / "credentials"
    directory.mkdir(mode=0o700)
    key = directory / "anthropic-api-key"
    key.write_text("sk-ant-" + "synthetic-test-value-0123456789")
    key.chmod(0o600)
    transport = Http(faults, **kw)
    reasoning = AnthropicMessagesReasoning(
        profile(), credentials_dir=directory, transport=transport
    )
    assert reasoning.model_id == MODEL
    w.provider = AnthropicLoopProvider(reasoning, marker={}, live=True)
    return transport


def _error(status, kind, **headers):
    found = {name.replace("_", "-"): value for name, value in headers.items()}
    return status, found, {"type": "error", "error": {"type": kind, "message": "x"}}


@pytest.mark.parametrize("at_count", [False, True])
@pytest.mark.parametrize(
    "fault", [_error(429, "rate_limit_error", retry_after="7"), _error(529, "overloaded_error")]
)
def test_a_providers_rate_limit_or_overload_is_repeated(tmp_path, fault, at_count):
    w = World(tmp_path, [], budget_cents=500)
    _anthropic(tmp_path, w, [fault], at_count=at_count)
    out = w.start()
    assert (out.state, out.final_text) == ("completed", "Done.")
    assert w.slept == [7.0 if fault[0] == 429 else 1.5]
    assert w.reservations() == ["released", "settled"]
    w.replays()


@pytest.mark.parametrize("at_count", [False, True])
@pytest.mark.parametrize(
    "fault", [_error(401, "authentication_error"), _error(400, "invalid_request_error")]
)
def test_bad_credentials_and_bad_requests_are_final(tmp_path, fault, at_count):
    w = World(tmp_path, [], budget_cents=500)
    transport = _anthropic(tmp_path, w, [fault] * 3, at_count=at_count)
    out = w.start()
    assert (out.state, out.code) == ("failed", "model_call_failed")
    assert transport.requests == 1 and w.slept == [] and w.notes("provider_fault") == []
    assert w.reservations() == ["released"]
    w.replays()


def test_a_used_up_quota_is_final_and_keeps_its_code(tmp_path):
    w = World(tmp_path, [], budget_cents=500)
    transport = _anthropic(tmp_path, w, [_error(402, "billing_error")] * 2)
    out = w.start()
    assert (out.state, out.code) == ("failed", "model_quota_exhausted")
    assert transport.requests == 1 and w.reservations() == ["released"]


def test_a_request_refused_before_it_left_is_final_and_unbilled(tmp_path):
    w = World(tmp_path, [], budget_cents=500)
    transport = _anthropic(tmp_path, w, [EgressRefused("no")] * 2)
    out = w.start()
    assert (out.state, out.code) == ("failed", "model_egress_refused")
    assert transport.requests == 1 and w.reservations() == ["released"]


def test_an_unexpected_error_never_shows_its_text(tmp_path):
    w = World(tmp_path, [], budget_cents=500)
    _anthropic(tmp_path, w, [])

    def broken(*args):
        raise RuntimeError("SENTINEL detail")

    w.provider.reasoning._turn = broken
    assert w.start().code == "model_call_failed"


@pytest.mark.parametrize("fault", [_error(500, "api_error"), TimeoutError("timed out")])
def test_a_provider_failure_that_may_be_billed_keeps_its_reservation(tmp_path, fault):
    w = World(tmp_path, [], budget_cents=500)
    _anthropic(tmp_path, w, [fault])
    assert w.start().state == "completed"
    assert w.reservations() == ["reserved", "settled"]
    assert [n["billing"] for n in w.notes("provider_fault")] == ["unknown"]


# -- the stop and kill signals --------------------------------------------------------------------


def test_one_failed_signal_read_is_read_again(tmp_path):
    w = World(tmp_path, [{"text": "Done."}])
    w.signals.down = 1
    assert w.start().state == "completed"
    assert w.slept == [SIGNAL_RETRY_SECONDS[0]]
    assert w.states() == [("running", None), ("completed", None)]


def test_no_model_call_starts_while_the_signals_are_unknown(tmp_path):
    w = World(tmp_path, [{"text": "Done."}])
    w.signals.down = 10**6
    out = w.start()
    assert (out.state, out.code) == ("waiting_signals", "signals_unavailable")
    assert w.slept == list(SIGNAL_RETRY_SECONDS)
    rows = len(w.rows)
    assert w.run().state == "waiting_signals" and len(w.rows) == rows
    assert w.provider.asked == 0 and w.reservations() == [] and w.h.control.requests == []
    assert w.parked()["parked_state"] == "waiting_signals"
    w.signals.down = 0
    assert w.run().state == "completed" and w.provider.asked == 1
    w.replays()


def test_no_tool_call_starts_while_the_signals_are_unknown(tmp_path):
    w = World(tmp_path, [{"tool_calls": [submit()]}, {"text": "Done."}])
    step = w.provider.step

    def then_lost(messages, tools):
        w.signals.down = 10**6
        return step(messages, tools)

    w.provider.step = then_lost
    assert w.start().state == "waiting_signals"
    assert w.h.control.requests == [] and w.h.control.effects == 0
    w.provider.step, w.signals.down = step, 0
    assert w.run().state == "completed" and w.h.control.effects == 1
    w.replays()


def test_signals_unknown_past_the_time_limit_stop_the_run(tmp_path):
    w = World(tmp_path, [{"text": "never"}])
    w.signals.down = 10**6
    w.start()
    w.h.clock.now += w.limits.max_duration_seconds
    out = w.run()
    assert (out.state, out.code) == ("stopped", "signals_unavailable")
    assert w.provider.asked == 0 and w.parked()["parked_state"] is None


# -- the spend ledger -------------------------------------------------------------------------


def test_a_ledger_outage_parks_and_resumes(tmp_path):
    w = World(tmp_path, [{"text": "Done."}])
    w.spend.down = True
    out = w.start()
    assert (out.state, out.code) == ("waiting_ledger", "spend_ledger_unavailable")
    rows = len(w.rows)
    assert w.run().state == "waiting_ledger" and len(w.rows) == rows
    assert w.provider.asked == 0 and w.parked()["parked_state"] == "waiting_ledger"
    w.spend.down = False
    out = w.run()
    assert (out.state, out.spent_cents) == ("completed", 1)
    assert w.reservations() == ["settled"] and w.parked()["parked_state"] is None
    w.replays()


def test_an_exhausted_budget_is_not_an_outage(tmp_path):
    w = World(tmp_path, [{"text": "never"}])
    w.spend.deny = "model_spend_cap_exceeded"
    out = w.start()
    assert (out.state, out.code) == ("budget_exhausted", "model_spend_cap_exceeded")
    assert w.provider.asked == 0 and w.parked() is None
    assert harness_code("failed", "spend_ledger_unavailable") == "control_unreachable"
    assert harness_code(out.state, out.code) == "harness_budget"


def test_a_ledger_away_past_the_time_limit_ends_the_run_with_its_own_code(tmp_path):
    w = World(tmp_path, [{"text": "never"}])
    w.spend.down = True
    w.start()
    w.h.clock.now += w.limits.max_duration_seconds
    out = w.run()
    assert (out.state, out.code) == ("failed", "spend_ledger_unavailable")


# -- whole answers -------------------------------------------------------------------------------


def _cut(text, reason="max_tokens", **extra):
    return {"text": text, "stop_reason": reason, **extra}


def test_a_cut_off_answer_is_continued_once(tmp_path):
    w = World(tmp_path, [_cut("First half, "), {"text": "second half."}])
    out = w.start()
    assert (out.state, out.final_text) == ("completed", "First half, second half.")
    assert len(w.notes("answer_continue")) == 1
    w.replays()


@pytest.mark.parametrize("reason", ["max_tokens", "model_context_window_exceeded"])
def test_an_answer_cut_off_twice_ends_truncated(tmp_path, reason):
    w = World(tmp_path, [_cut("One, ", reason), _cut("two", reason), {"text": "never"}])
    out = w.start()
    assert (out.state, out.code) == ("failed", "answer_truncated")
    assert out.final_text == "One, two" and w.provider.asked == 2
    w.replays()


def test_a_tool_call_in_a_cut_off_answer_is_never_run(tmp_path):
    cut = {"tool_calls": [submit()], "stop_reason": "max_tokens"}
    w = World(tmp_path, [cut, {"text": "Done."}])
    assert w.start().state == "completed"
    assert w.h.control.requests == []
    w.replays()


@pytest.mark.parametrize(
    "answer, code",
    [
        ({"text": ""}, "answer_empty"),
        ({"text": "  \n"}, "answer_empty"),
        (_cut("I cannot help.", "refusal"), "answer_refused"),
        (_cut("", "refusal"), "answer_refused"),
    ],
)
def test_an_empty_or_refused_answer_is_never_completed(tmp_path, answer, code):
    w = World(tmp_path, [answer])
    out = w.start()
    assert (out.state, out.code) == ("failed", code)
    assert "completed" not in [state for state, _ in w.states()]
    w.replays()


# -- kill, stop and pause -----------------------------------------------------------------------


def _park(w, state):
    """Bring the run to a parked state whose cause then lasts."""
    if state == "waiting_signals":
        w.signals.down = 10**6
    elif state == "waiting_ledger":
        w.spend.down = True
    elif state == "waiting_provider":
        w.provider.faults = [ProviderError("model_rate_limited", retry_after=600.0, **LIMITED)]
    elif state == "paused":
        w.signals.pause = {"ref": "1", "requested_at": None}
    else:
        request = w.h.control.request

        def lost(method, path, body, key, headers=None):
            if path.endswith("/commit"):
                w.commits += 1
                raise TimeoutError("timed out")
            return request(method, path, body, key, headers)

        w.commits, w.h.control.request = 0, lost
    assert w.start().state == state


PARKED = ["waiting_outcome", "waiting_signals", "waiting_provider", "waiting_ledger", "paused"]


@pytest.mark.parametrize("state", PARKED)
def test_a_kill_ends_every_parked_run(tmp_path, state):
    w = World(tmp_path, [{"tool_calls": [submit()]}, {"text": "never"}])
    _park(w, state)
    asked, sent = w.provider.asked, getattr(w, "commits", 0)
    w.kill()
    w.loop().stop("r1")  # a kill also wins over a stop
    out = w.run()
    assert (out.state, out.code) == ("killed", "killed")
    assert w.provider.asked == asked and getattr(w, "commits", 0) == sent
    parked = w.parked()
    assert parked is None or parked["parked_state"] is None
    assert w.run().state == "killed"  # and it stays ended
    w.replays()


@pytest.mark.parametrize("state", PARKED)
def test_a_stop_ends_every_parked_run(tmp_path, state):
    w = World(tmp_path, [{"tool_calls": [submit()]}, {"text": "never"}])
    _park(w, state)
    w.loop().stop("r1")
    out = w.run()
    assert (out.state, out.code) == ("stopped", "run_stopped")
    w.replays()


def test_a_pause_in_mid_run_parks_and_resumes(tmp_path):
    w = World(tmp_path, [{"tool_calls": [read()]}, {"text": "Done."}], max_duration_seconds=600)
    step = w.provider.step

    def then_paused(messages, tools):
        w.signals.pause = {"ref": "7", "requested_at": None}
        return step(messages, tools)

    w.provider.step = then_paused
    out = w.start()
    assert (out.state, out.code) == ("paused", "run_paused")
    assert w.h.control.requests == []  # the call it chose waits too
    rows = len(w.rows)
    w.h.clock.now += 86_400  # a pause is not run time
    assert w.run().state == "paused" and len(w.rows) == rows
    w.provider.step, w.signals.pause = step, None
    assert w.run().state == "completed" and len(w.h.control.requests) == 1
    w.replays()


def test_the_control_planes_pause_and_level_are_optional(tmp_path):
    w = World(tmp_path, [{"text": "Done."}])
    control = ControlSignals(w.h.control, PROJECT)
    view = control.poll("r1")
    assert (view.pause, view.involvement_level, view.unavailable) == (None, None, False)

    w.h.control.signals |= {"pause": {"ref": 9, "requested_at": "t"}, "involvement_level": "high"}
    view = control.poll("r1")
    assert view.pause and view.involvement_level == "high"
    loop = w.loop(signals=CombinedSignals(w.signals, control))
    out = loop.start("r1", "Goal.", allowlist=ALL_TOOLS, limits=w.limits)
    assert out.state == "paused" and loop.involvement_level == "high"

    del w.h.control.signals["pause"]
    assert loop.run("r1").state == "completed"
    # A level that is not text is no level, and an unexpected pause value is still a pause.
    w.h.control.signals |= {"pause": True, "involvement_level": 3}
    view = control.poll("r1")
    assert view.pause and view.involvement_level is None


def test_the_signals_route_reports_only_its_own_agents_pause(tmp_path):
    env = Env(tmp_path)
    env.submit()
    env.agent(["loop:pause"], "host")
    env.human("person")
    client = TestClient(create_app(env.state))
    base = f"/projects/{env.project['id']}"

    class Wire:
        def request(self, method, path, body, key, headers=None):
            found = client.request(method, path, json=body, headers=_agent("host"))
            return found.status_code, {}, found.json()

    def paused(agent):
        view = ControlSignals(Wire(), env.project["id"]).poll(f"{agent}.20261223T000000Z.w1")
        assert not view.unavailable and view.involvement_level == "hands_on"
        return view.pause is not None

    def owner(action):
        headers = {**_auth("person"), "Idempotency-Key": action}
        found = client.post(f"{base}/agents/a-one/{action}", headers=headers, json={"reason": "x"})
        assert found.status_code == 201, found.text

    assert not paused("a-one")
    owner("pause")
    assert paused("a-one") and not paused("b-two")
    owner("resume")
    assert not paused("a-one")


def test_a_pause_follows_the_agent_that_reported_the_run(tmp_path):
    env = Env(tmp_path)
    env.submit()
    env.agent(["loop:pause"], "host")
    env.human("person")
    client = TestClient(create_app(env.state))
    base = f"/projects/{env.project['id']}"

    def post(path, headers, body):
        headers = {**headers, "Idempotency-Key": path.replace("/", "-")}
        found = client.post(base + path, headers=headers, json=body)
        assert found.status_code == 201, found.text

    def report(agent, open_runs=(), logged=()):
        log = [{"run_id": run_id, "seq": 1, "line": "x"} for run_id in logged]
        body = {"status": {"state": "running", "open_runs": list(open_runs)}, "log": log}
        post(f"/agents/{agent}/reports", _agent("host"), body)

    def owner(agent, action):
        post(f"/agents/{agent}/{action}", _auth("person"), {"reason": "x"})

    def paused(run_id):
        found = client.get(f"{base}/agent-runs/{run_id}/signals", headers=_agent("host"))
        assert found.status_code == 200, found.text
        return "pause" in found.json()

    opaque, logged, foreign = "run-opaque-42", "run-opaque-43", "a-one.moved.w1"
    report("a-one", [opaque], [logged])
    report("b-two", [foreign, "run-opaque-4"])
    assert not paused(opaque)
    owner("a-one", "pause")
    assert paused(opaque) and paused(logged)
    # The record decides over the name, and only a whole run id matches.
    assert not paused(foreign) and not paused("run-opaque-4")
    # Without a record the name is all there is; an unknown opaque run belongs to nobody.
    assert paused("a-one.20261223T000000Z.w9") and not paused("run-opaque-44")
    owner("b-two", "pause")
    owner("a-one", "resume")
    assert not paused(opaque) and not paused(logged) and paused(foreign)


def test_a_run_without_a_level_behaves_as_before(tmp_path):
    w = World(tmp_path, [{"text": "Done."}])
    loop = w.loop()
    out = loop.start("r1", "Goal.", allowlist=ALL_TOOLS, limits=w.limits)
    assert out.state == "completed" and loop.involvement_level is None
    assert w.states() == [("running", None), ("completed", None)] and w.slept == []


# -- repeated calls ------------------------------------------------------------------------------

STATUS = {"tool_calls": [{"name": "tessera_status", "arguments": {}}]}


def test_changed_results_start_the_count_again(tmp_path):
    w = World(tmp_path, [STATUS] * 9 + [{"text": "Done."}], max_steps=16)
    request, seen = w.h.control.request, []

    def moving(method, path, body, key, headers=None):
        if path.endswith("/status"):
            seen.append(path)
            return 200, {}, {"finished": len(seen) // 2}  # each result comes back twice
        return request(method, path, body, key, headers)

    w.h.control.request = moving
    assert w.start().state == "completed"
    assert len(seen) == 9 and w.notes("unchanged_repeat") == []


def test_unchanged_repeats_warn_then_end_with_a_handoff(tmp_path):
    w = World(tmp_path, [STATUS] * 5 + [{"text": "I was repeating myself."}], max_steps=16)
    warned_at = []
    step = w.provider.step

    def watched(messages, tools):
        if any("Repeating it" in str(m.get("content")) for m in messages):
            warned_at.append(w.provider.asked)
        return step(messages, tools)

    w.provider.step = watched
    out = w.start()
    assert (out.state, out.code) == ("failed", "no_progress")
    assert out.final_text == "I was repeating myself."
    calls = [e for e in w.rows if e["kind"] == "tool_call"]
    assert len(calls) == 5  # the first call and its fourth unchanged repeat
    assert warned_at[0] == 3  # shown right after the second unchanged repeat
    assert len(w.notes("unchanged_repeat")) == 1
    (handoff,) = w.notes("handoff")
    assert handoff["code"] == "no_progress"
    assert harness_code(out.state, out.code) == "harness_stuck"
    w.replays()


# -- the handoff before a limit ------------------------------------------------------------------


def test_the_last_step_is_kept_for_a_handoff(tmp_path):
    script = [{"tool_calls": [read(f"c-{i}")]} for i in range(2)]
    w = World(tmp_path, [*script, {"text": "Read two; read c-2 next."}], max_steps=3)
    out = w.start()
    assert (out.state, out.code, out.steps) == ("step_limit", "step_limit", 3)
    assert out.final_text == "Read two; read c-2 next."
    assert "step_limit" in w.notes("handoff")[0]["text"]
    w.replays()


def test_a_handoff_runs_no_tool_call(tmp_path):
    script = [{"tool_calls": [read()]}, {"text": "Left it open.", "tool_calls": [submit()]}]
    w = World(tmp_path, script, max_steps=2)
    out = w.start()
    assert (out.state, out.final_text) == ("step_limit", "Left it open.")
    assert w.h.control.effects == 0 and len(w.h.control.requests) == 1
    w.replays()


def test_a_handoff_before_the_budget_ends(tmp_path):
    costly = {"tool_calls": [read()], "cost_cents": 10}
    w = World(tmp_path, [costly, {"text": "Out of money.", "cost_cents": 10}], budget_cents=20)
    out = w.start()
    assert (out.state, out.code) == ("budget_exhausted", "budget_exceeded")
    assert out.final_text == "Out of money." and out.spent_cents == 20
    w.replays()


def test_a_handoff_before_the_time_limit(tmp_path):
    w = World(tmp_path, [{"tool_calls": [read()]}, {"text": "Out of time."}])
    step = w.provider.step

    def slow(messages, tools):
        w.h.clock.now += 3550 if w.provider.asked == 0 else 1
        return step(messages, tools)

    w.provider.step = slow
    out = w.start()
    assert (out.state, out.code, out.final_text) == ("failed", "wall_clock", "Out of time.")
    w.replays()


def test_a_kill_is_not_renamed_by_a_handoff(tmp_path):
    w = World(tmp_path, [{"tool_calls": [read()]}, {"text": "never"}], max_steps=2)
    step = w.provider.step

    def fails_late(messages, tools):
        if w.provider.asked == 1:
            w.provider.faults = [ProviderError("model_rate_limited", retry_after=600.0, **LIMITED)]
        return step(messages, tools)

    w.provider.step = fails_late
    assert w.start().state == "waiting_provider" and fold(w.h.log, "r1").handoff
    w.kill()
    assert w.run().code == "killed"
    w.replays()


def test_a_small_budget_still_leaves_room_for_work(tmp_path):
    """Two worst-case calls are the least a host accepts; cheap steps must not end the run."""
    cheap = [{"tool_calls": [read(f"c-{i}")], "worst_case_cents": 10} for i in range(4)]
    w = World(tmp_path, [*cheap, {"text": "Done.", "worst_case_cents": 10}], budget_cents=20)
    out = w.start()
    assert (out.state, out.steps) == ("completed", 5) and w.notes("handoff") == []
    w.replays()


def test_a_small_budget_ends_with_a_handoff_once_it_is_used(tmp_path):
    steps = [
        {"tool_calls": [read(f"c-{i}")], "cost_cents": 3, "worst_case_cents": 10} for i in range(3)
    ]
    last = {"text": "Out of money.", "cost_cents": 3, "worst_case_cents": 10}
    w = World(tmp_path, [*steps, last], budget_cents=20)
    out = w.start()
    assert (out.state, out.final_text, out.steps) == ("budget_exhausted", "Out of money.", 4)
    w.replays()


def test_a_larger_budget_keeps_a_whole_worst_case_call_for_the_handoff(tmp_path):
    steps = [
        {"tool_calls": [read(f"c-{i}")], "cost_cents": 6, "worst_case_cents": 10} for i in range(3)
    ]
    last = {"text": "Out of money.", "worst_case_cents": 10}
    w = World(tmp_path, [*steps, last], budget_cents=30)
    out = w.start()
    # 12 cents are left after the third step: not enough for another of 6 and the handoff's 10.
    assert (out.state, out.final_text, out.steps) == ("budget_exhausted", "Out of money.", 4)
    w.replays()


@pytest.mark.parametrize("worst", [14, 15, 16, 17, 20])
def test_a_run_goes_on_while_the_budget_pays_for_a_step_and_the_handoff(tmp_path, worst):
    """24 of 50 cents spent and no call above 6: whatever the worst case, 26 cents pay for one
    more step and for the handoff kept behind it."""
    costs = [5, 3, 5, 6, 5]
    steps = [
        {"tool_calls": [read(f"c-{i}")], "cost_cents": cost, "worst_case_cents": worst}
        for i, cost in enumerate(costs)
    ]
    done = {"text": "Done.", "cost_cents": 6, "worst_case_cents": worst}
    w = World(tmp_path, [*steps, done], budget_cents=50)
    out = w.start()
    assert (out.state, out.steps, out.spent_cents) == ("completed", 6, 30)
    assert w.notes("handoff") == []
    w.replays()


@pytest.mark.parametrize("budget", range(20, 61, 3))
def test_a_budget_too_small_for_the_work_always_ends_with_a_handoff(tmp_path, budget):
    """The worst case grows with the conversation, by a cent a step here: the handoff is still
    affordable when it is asked for, at any budget."""
    script = [
        {"tool_calls": [read(f"c-{i}")], "cost_cents": 5, "worst_case_cents": 8 + i}
        for i in range(14)
    ]
    w = World(tmp_path, script, budget_cents=budget, max_steps=20)
    provider_step = w.provider.step
    asked = []

    def step(messages, tools):
        asked.append("This run is ending" in str(messages[-1].get("content")))
        return provider_step(messages, tools)

    w.provider.step = step
    out = w.start()
    assert (out.state, out.code) == ("budget_exhausted", "budget_exceeded")
    assert asked[-1] and not any(asked[:-1]) and out.spent_cents <= budget


def test_no_handoff_is_asked_for_before_a_step_gave_a_result(tmp_path):
    refused = {"tool_calls": [{"name": "tessera_wipe", "arguments": {}}]}
    w = World(tmp_path, [refused, {"text": "Done another way."}], max_steps=2)
    out = w.start()
    assert (out.state, out.final_text) == ("completed", "Done another way.")
    assert w.notes("handoff") == []
    w.replays()

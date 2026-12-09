"""The supervisor's watchdog runner (ADR 0281): cadence, guarded actions, unknowns."""

from __future__ import annotations

from test_agent_campaign_ops import Inner
from test_agent_policy import World, submit

from tessera_agent import watchdog_policy as wp
from tessera_agent.agent_ops import op_records, render_actions
from tessera_agent.agent_policy import PolicyToolExecutor
from tessera_agent.watchdog_runner import Readers, WatchdogRunner, meminfo_reader

GB = 1024**3


def _world(tmp_path):
    w = World(tmp_path)
    w.run("r1", [{"tool_calls": [submit()]}, {"text": "Submitted."}])
    inner = Inner()
    gate = PolicyToolExecutor(inner, w.budget)
    return w, inner, gate


def _runner(w, gate, *, live=("cmp-1",), events=None, memory=(4 * GB, 0), views=None):
    readers = Readers(
        live_campaigns=lambda: list(live),
        stage_status=lambda c: (views or {}).get(c, {"stages": []}),
        memory=lambda: memory,
        events=lambda: events,
        revision=lambda c: 1,
    )
    return WatchdogRunner(gate, readers, clock=w.budget.clock)


def _records(w):
    (proposal,) = [p for p in w.budget.proposals.list() if p["campaign_id"] == "cmp-1"]
    return op_records(proposal)


def test_ticks_only_with_live_campaigns(tmp_path):
    w, inner, gate = _world(tmp_path)
    tick = _runner(w, gate, live=()).tick()
    assert tick.ran is False and inner.sent == []
    assert "live_campaigns" in tick.read_seconds


def test_cadence_is_at_most_every_five_minutes(tmp_path):
    w, inner, gate = _world(tmp_path)
    runner = _runner(w, gate)
    assert runner.tick().ran is True
    assert runner.tick().ran is False  # same clock: not due yet
    runner.last_tick -= 300
    assert runner.tick().ran is True


def test_never_starts_a_model_call(tmp_path):
    w, inner, gate = _world(tmp_path)
    runner = _runner(w, gate)
    assert not any("model" in name for name in vars(runner))
    runner.tick()
    assert all(name.startswith("tessera_") for name, _, _ in inner.sent)


def test_a_pause_decision_pauses_through_the_boundary_and_is_audited(tmp_path):
    w, inner, gate = _world(tmp_path)
    now = w.budget.clock()
    events = [wp.Event(f"g{i}", wp.GIVE_UP, "cmp-1", now - 60 * i) for i in range(3)]
    tick = _runner(w, gate, events=events).tick()
    assert [d.kind for d in tick.decisions] == [wp.PAUSE]
    assert [name for name, _, _ in inner.sent] == ["tessera_pause_campaign"]
    assert inner.sent[0][2].startswith("watchdog:pause:cmp-1")
    (record,) = _records(w)
    assert record["action"] == "pause" and record["outcome"] == "done"
    assert record["by"] == "watchdog" and sorted(record["event_ids"]) == ["g0", "g1", "g2"]
    assert "read_seconds" in record and "meminfo" in tick.read_seconds
    assert render_actions([record])[0].startswith("Paused ")
    # The same events never pause twice.
    runner = _runner(w, gate, events=events)
    runner.tick()
    assert len(inner.sent) == 1


def test_unknown_inputs_do_nothing(tmp_path):
    w, inner, gate = _world(tmp_path)

    def broken():
        raise OSError("unreadable")

    readers = Readers(
        live_campaigns=lambda: ["cmp-1"],
        stage_status=lambda c: (_ for _ in ()).throw(LookupError(c)),
        memory=broken,
        events=broken,
    )
    tick = WatchdogRunner(gate, readers, clock=w.budget.clock).tick()
    assert tick.ran is True and inner.sent == [] and _records(w) == []


def test_a_hang_is_reported_once_into_the_digest(tmp_path):
    """A hang from the server's watch facts (fenced lease, live check still running, no
    outcome): reported once, never paused, no model call."""
    w, inner, gate = _world(tmp_path)
    now = w.budget.clock()
    from datetime import UTC, datetime

    issued = datetime.fromtimestamp(now - 600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    facts = {
        "attempts": [
            {
                "stage_key": "train",
                "attempt": 1,
                "state": "running",
                "hung": True,
                "lease_fenced": True,
                "first_lease_issued_at": issued,
                "outcome_recorded": False,
                "live_check_running": True,
            }
        ],
        "lost_lease_event_ids": [],
        "lost_lease_event_at": [],
        "give_up_events": "unknown",
    }
    runner = _runner(w, gate)
    runner.readers.watch_facts = lambda c: facts
    tick = runner.tick()
    assert [d.kind for d in tick.decisions] == [wp.REPORT_HANG]
    assert "watch_facts:cmp-1" in tick.read_seconds
    assert inner.sent == []
    runner.last_tick -= 300
    runner.tick()
    assert [r["action"] for r in _records(w)] == ["report_hang"]


def test_meminfo_reader(tmp_path):
    path = tmp_path / "meminfo"
    path.write_text("MemAvailable:  524288 kB\nSwapTotal: 2048 kB\nSwapFree: 1024 kB\n")
    assert meminfo_reader(str(path)) == (512 * 1024 * 1024, 1024 * 1024)
    assert meminfo_reader(str(tmp_path / "missing")) == (None, None)
    path.write_text("nothing useful\n")
    assert meminfo_reader(str(path)) == (None, None)


def test_ops_gate_rejects_an_exit1_rerun_with_unknown_facts(tmp_path):
    """A stage-status read does not carry the guardian stop or the output digest: the policy
    sees them as unknown and only reports; nothing is rerun."""
    w, inner, gate = _world(tmp_path)
    view = {
        "stages": [
            {
                "stage_key": "train",
                "latest_attempt": {
                    "attempt": 1,
                    "status": "failed_permanent",
                    "failure_class": "salad_container_exited_nonzero",
                    "exit_code": 1,
                },
            }
        ]
    }
    tick = _runner(w, gate, views={"cmp-1": view}).tick()
    assert inner.sent == []
    assert wp.RERUN not in [d.kind for d in tick.decisions]


def test_digest_lines_for_rerun_report_and_recommend_end():
    base = {"campaign_name": "P1", "at": 0, "outcome": "done"}
    rerun = {
        **base,
        "action": "retry",
        "rule": "exit1_identical",
        "rerun_number": 1,
        "stage_key": "s89-seg1",
    }
    report = {**base, "action": "report", "outcome": "reported", "stage_key": "s89-seg1"}
    hang = {**base, "action": "report_hang", "outcome": "reported", "predicted_clear_at": 7200}
    end = {**base, "action": "recommend_end_hung", "outcome": "reported", "stage_key": "a"}
    refused = {**base, "action": "retry", "outcome": "refused", "code": "retry_exit1_identical"}
    lines = render_actions([rerun, report, hang, end, refused])
    assert lines[0] == (
        'Reran stage s89-seg1 of campaign "P1" at 12:00 AM UTC after an exit-1 crash with '
        "identical output, rerun 1 of 2."
    )
    assert "did not rerun it" in lines[1] and "s89-seg1" in lines[1]
    assert "expect it to clear by 2:00 AM UTC" in lines[2]
    assert "recommend ending that live check" in lines[3]
    assert "identical exit-1 rerun rule" in lines[4]
    for line in lines:
        assert "exit1_identical" not in line and "sha" not in line


def test_an_unknown_revision_takes_no_action_and_is_audited(tmp_path):
    w, inner, gate = _world(tmp_path)
    runner = _runner(w, gate, memory=(int(0.4 * GB), 0))
    runner.readers.revision = lambda c: None
    tick = runner.tick()
    assert tick.outcomes == [(wp.PAUSE, "revision_unknown")] and inner.sent == []
    (record,) = _records(w)
    assert record["outcome"] == "refused" and record["code"] == "revision_unknown"


def test_pause_carries_the_campaigns_revision(tmp_path):
    w, inner, gate = _world(tmp_path)
    runner = _runner(w, gate, memory=(int(0.4 * GB), 0))
    runner.readers.revision = lambda c: 7
    runner.tick()
    ((name, args, _),) = inner.sent
    assert name == "tessera_pause_campaign" and args["expected_revision"] == 7


_NO_LOST = {"attempts": [], "lost_lease_event_ids": [], "lost_lease_event_at": []}


def _acted(tick):
    return [d.kind for d in tick.decisions if d.kind != wp.NOOP]


def _facts_runner(w, gate, *, memory, facts=_NO_LOST):
    runner = _runner(w, gate, memory=memory)  # the events reader answers None (no source)
    runner.readers.watch_facts = lambda c: facts
    return runner


def test_the_watchdog_resumes_its_own_pause_after_five_calm_minutes(tmp_path):
    """Review round 1: with the watch-facts read answering and no lost lease, events are known
    (empty), so a pause the watchdog made is resumed once memory recovers and it is calm."""
    w, inner, gate = _world(tmp_path)
    low = _facts_runner(w, gate, memory=(int(0.4 * GB), 0))
    assert _acted(low.tick()) == [wp.PAUSE]
    w.h.clock.now += 120  # memory back, not yet five calm minutes
    early = _facts_runner(w, gate, memory=(8 * GB, 0))
    assert _acted(early.tick()) == []
    w.h.clock.now += 400
    tick = _facts_runner(w, gate, memory=(8 * GB, 0)).tick()
    assert _acted(tick) == [wp.RESUME]
    assert [name for name, _, _ in inner.sent] == [
        "tessera_pause_campaign",
        "tessera_resume_campaign",
    ]
    assert [(r["action"], r["outcome"], r["by"]) for r in _records(w)] == [
        ("pause", "done", "watchdog"),
        ("resume", "done", "watchdog"),
    ]


def test_no_resume_when_the_watch_facts_read_fails(tmp_path):
    w, inner, gate = _world(tmp_path)
    _facts_runner(w, gate, memory=(int(0.4 * GB), 0)).tick()
    w.h.clock.now += 1000
    runner = _facts_runner(w, gate, memory=(8 * GB, 0))
    runner.readers.watch_facts = lambda c: (_ for _ in ()).throw(OSError("unreadable"))
    assert _acted(runner.tick()) == []
    # A facts answer without its lost-lease list is unknown too.
    runner = _facts_runner(w, gate, memory=(8 * GB, 0), facts={"attempts": []})
    runner.last_tick = None
    assert _acted(runner.tick()) == []
    assert [name for name, _, _ in inner.sent] == ["tessera_pause_campaign"]


def test_the_watchdog_never_resumes_a_pause_the_model_made(tmp_path):
    w, inner, gate = _world(tmp_path)
    (proposal,) = [p for p in w.budget.proposals.list() if p["campaign_id"] == "cmp-1"]
    gate.ops.record(
        proposal,
        "pause",
        {"campaign_id": "cmp-1", "reason": "the model wanted a look"},
        outcome="done",
        code=None,
        run_id="r1",
        by="agent",
        now=w.h.clock() - 3600,
    )
    tick = _facts_runner(w, gate, memory=(8 * GB, 0)).tick()
    assert _acted(tick) == [] and inner.sent == []
    # A later model pause over a watchdog pause is the model's too.
    from tessera_agent.watchdog_runner import paused_by_watchdog

    history = [
        {"campaign_id": "c", "action": "pause", "outcome": "done", "by": "watchdog", "at": 1},
        {"campaign_id": "c", "action": "pause", "outcome": "done", "by": "agent", "at": 2},
    ]
    assert paused_by_watchdog(history, "c") is False
    assert paused_by_watchdog(history[:1], "c") is True
    history.append({"campaign_id": "c", "action": "resume", "outcome": "done", "by": "agent",
                    "at": 3})
    assert paused_by_watchdog(history, "c") is False

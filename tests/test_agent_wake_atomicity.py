"""No campaign wake is lost or doubled: a transition and its wake are one transaction, a status
the model saw wakes nobody, a parked run is not joined by a scheduled one, and the reads made
while parked are in the run log."""

from __future__ import annotations

import sqlite3

import pytest
from agent_host_support import AGENT, CAMPAIGN, HostRig, wait
from agent_loop_support import PROJECT, limits

from tessera_agent.agent_loop import WAIT_TOOL, fold, replay
from tessera_agent.agent_policy import AgentPolicy
from tessera_agent.agent_proposals import atomic

DONE = {"text": "Noted."}


@pytest.fixture
def rig(tmp_path):
    return HostRig(tmp_path)


def _state(rig, pid):
    return rig.hosted[AGENT].budget.proposals.show(pid)["state"]


def _wakes(rig):
    """Every reason any wake of the agent ever had, in order."""
    pending = rig.book.pending(AGENT)
    every = [*rig.book.started(AGENT), *([pending] if pending else [])]
    return [reason for w in every for reason in w["reasons"] if reason.startswith("campaign_")]


def _fails_once(monkeypatch, target, name, when=lambda *a, **k: True, error=None):
    real, failed = getattr(target, name), []

    def flaky(*args, **kwargs):
        if not failed and when(*args, **kwargs):
            failed.append(1)
            raise error or sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, flaky)
    return failed


def _host_reads(rig, monkeypatch, *stale):
    """The host's own next reads of the campaign answer ``stale`` (None: unreadable)."""
    channel, answers = rig.hosted[AGENT].channel, list(stale)
    real = channel.read_campaign
    monkeypatch.setattr(channel, "read_campaign", lambda c: answers.pop(0) if answers else real(c))


# -- the transition and its wake ----------------------------------------------------------------


@pytest.mark.parametrize("status, reason", [("failed", "campaign_failed"), ("blocked", None)])
def test_a_wake_that_cannot_be_queued_rolls_its_transition_back(rig, monkeypatch, status, reason):
    pid = rig.campaign()
    rig.moves(status)
    failed = _fails_once(monkeypatch, rig.book, "add_wake")
    rig.tick()
    assert failed and _state(rig, pid) == "submitted" and _wakes(rig) == []
    assert any("wake not queued (OperationalError)" in line for line in rig.printed)
    rig.plays(DONE)
    rig.tick()
    assert _wakes(rig) == ([reason] if reason else ["campaign_approved", "campaign_blocked"])
    for _ in range(3):
        rig.tick()
    assert len(_wakes(rig)) == (1 if reason else 2)


def test_the_second_wake_of_one_transition_failing_undoes_the_first(rig, monkeypatch):
    pid = rig.campaign()
    rig.moves("blocked")  # approved, and blocked since: two reasons
    _fails_once(monkeypatch, rig.book, "add_wake", lambda a, reason, *_: "blocked" in reason)
    rig.tick()
    assert _state(rig, pid) == "submitted" and rig.book.pending(AGENT) is None


def test_a_host_that_dies_between_the_two_writes_loses_nothing(rig, monkeypatch):
    pid = rig.campaign()
    rig.moves("stopped")
    _fails_once(monkeypatch, rig.book, "add_wake", error=SystemExit("killed"))
    with pytest.raises(SystemExit):
        rig.tick()
    assert _state(rig, pid) == "submitted" and not rig.store.db.in_transaction
    rig.restart()
    rig.plays(DONE)
    rig.tick()
    assert _state(rig, pid) == "withdrawn" and _wakes(rig) == ["campaign_stopped"]


def test_one_proposals_failed_wake_does_not_undo_anothers(rig, monkeypatch):
    first, second = rig.campaign("camp-1"), rig.campaign("camp-2")
    rig.moves("stopped", "camp-1")
    rig.moves("stopped", "camp-2")
    _fails_once(
        monkeypatch, rig.book, "add_wake", lambda a, r, item, *_: item["campaign_id"] == "camp-1"
    )
    rig.plays(DONE)
    rig.tick()
    assert (_state(rig, first), _state(rig, second)) == ("submitted", "withdrawn")
    rig.plays(DONE)
    rig.tick()
    assert _wakes(rig) == ["campaign_stopped"] * 2


def test_a_partly_recorded_approval_keeps_its_wake(rig, monkeypatch):
    """``submitted`` -> ``running`` writes ``approved`` first; ``running`` then fails."""
    pid = rig.campaign()
    rig.moves("running")
    log = rig.hosted[AGENT].budget.proposals
    failed = _fails_once(monkeypatch, log, "record", lambda **kw: kw["state"] == "running")
    rig.tick()
    assert failed and _state(rig, pid) == "submitted"  # not left at ``approved``
    rig.plays(DONE)
    rig.tick()
    assert _state(rig, pid) == "running" and _wakes(rig) == ["campaign_approved"]


def test_atomic_joins_an_open_transaction(rig):
    db = rig.store.db
    with pytest.raises(ValueError), atomic(db):
        rig.book.add_wake(AGENT, "schedule", None, 1.0)
        assert db.in_transaction  # the inner write did not commit on its own
        raise ValueError
    assert not db.in_transaction and rig.book.pending(AGENT) is None
    rig.book.add_wake(AGENT, "schedule", None, 1.0)
    assert not db.in_transaction and rig.book.pending(AGENT)["reasons"] == ["schedule"]


def test_a_stray_transaction_is_refused_not_joined(rig):
    """Joined, these writes would look recorded while nothing would ever commit them."""
    pid = rig.campaign()
    db, log = rig.store.db, rig.hosted[AGENT].budget.proposals
    history = log.show(pid)["history"]
    db.execute("BEGIN")
    db.execute("INSERT INTO agent_host_cursors(agent,inbox_cursor) VALUES ('stray',7)")
    for write in (
        lambda: rig.book.add_wake(AGENT, "schedule", None, 1.0),
        lambda: rig.book.advance(AGENT, 5),
        lambda: log.annotate(pid, now=1.0, campaign_status="running"),
    ):
        with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
            write()
        assert db.in_transaction  # not ours to end, either
    db.rollback()
    assert rig.book.pending(AGENT) is None and log.show(pid)["history"] == history
    assert rig.book.cursor("stray")["inbox_cursor"] == 0
    rig.book.add_wake(AGENT, "schedule", None, 1.0)
    assert not db.in_transaction and rig.book.pending(AGENT)["reasons"] == ["schedule"]


def test_a_cursor_that_cannot_be_moved_leaves_no_transaction_open(rig):
    before = rig.book.cursor(AGENT)
    with pytest.raises(sqlite3.Error):
        rig.book.advance(AGENT, object())  # fails after the row's first write
    assert not rig.store.db.in_transaction and rig.book.cursor(AGENT) == before
    rig.book.advance(AGENT, 5)
    assert not rig.store.db.in_transaction and rig.book.cursor(AGENT)["inbox_cursor"] == 5


# -- the schedule beside a parked run -----------------------------------------------------------


@pytest.fixture
def hourly(tmp_path):
    return HostRig(tmp_path, schedule_hours=1, max_duration_seconds=3600)


def _parks(rig, *after, **arguments):
    rig.say()
    rig.plays(wait(**arguments), *after)
    assert rig.tick() == "waiting_campaign"
    return rig.runs()[-1]


def _submitted_running(rig):
    """A running campaign whose approval has already woken the agent."""
    pid = rig.campaign(status="running")
    rig.plays(DONE)
    rig.tick()
    return pid


@pytest.mark.parametrize("news", [False, True])
def test_a_due_schedule_starts_no_second_run_beside_a_parked_one(rig, news):
    _submitted_running(rig)
    run_id = _parks(rig, DONE)
    runs = rig.runs()
    # Due while parked, with (or without) news of the awaited campaign in the same wake.
    rig.book.add_wake(AGENT, "schedule", None, rig.now)
    if news:
        rig.book.add_wake(AGENT, "campaign_approved", {"campaign_id": CAMPAIGN}, rig.now)
    for _ in range(3):
        assert rig.tick() == "waiting_campaign"
    assert rig.runs() == runs and "schedule" in rig.book.pending(AGENT)["reasons"]
    rig.moves("succeeded")
    rig.plays(DONE)
    rig.tick()
    # The parked run ended; only then does the check-in start, without the news it answered.
    assert rig.log.last_state(run_id)["state"] == "completed"
    assert len(rig.runs()) == len(runs) + 1 and rig.last_wake()["reasons"] == ["schedule"]


def test_the_schedule_itself_becomes_due_while_parked(hourly):
    _submitted_running(hourly)
    _parks(hourly, DONE)
    runs = hourly.runs()
    hourly.hosted[AGENT].profile.__dict__["schedule_seconds"] = 60
    assert hourly.tick(61.0) == "waiting_campaign"
    assert hourly.runs() == runs and hourly.book.pending(AGENT)["reasons"] == ["schedule"]


def test_an_owner_message_or_another_campaigns_news_still_starts_a_run(rig):
    _submitted_running(rig)
    parked = _parks(rig, DONE)
    rig.book.add_wake(AGENT, "schedule", None, rig.now)
    rig.say("Now, please.")
    rig.plays(DONE)
    assert rig.tick() == "waiting_campaign"
    assert set(rig.last_wake()["reasons"]) == {"schedule", "owner_message"}
    rig.campaign("camp-2")
    rig.moves("failed", "camp-2")
    rig.plays(DONE)
    assert rig.tick() == "waiting_campaign"
    assert rig.last_wake()["reasons"] == ["campaign_failed"]
    assert rig.log.last_state(parked)["state"] == "waiting_campaign"


# -- a status the model has seen ------------------------------------------------------------------


@pytest.mark.parametrize("stale", [{"status": "running"}, None])
@pytest.mark.parametrize("status", ["succeeded", "blocked"])
def test_a_wait_that_reads_ahead_of_the_host_leaves_no_second_wake(rig, monkeypatch, stale, status):
    _submitted_running(rig)
    run_id = _parks(rig, DONE)
    runs, before = rig.runs(), _wakes(rig)
    rig.moves(status)
    _host_reads(rig, monkeypatch, stale)  # the host's read came first, or failed
    assert rig.tick() == "idle" and rig.log.last_state(run_id)["state"] == "completed"
    rig.restart()  # what was seen is durable
    for _ in range(3):
        assert rig.tick() == "idle"
    assert rig.runs() == runs and _wakes(rig) == before


@pytest.mark.parametrize("status", ["succeeded", "blocked", "running"])
def test_a_wait_answered_at_once_leaves_no_second_wake(rig, monkeypatch, status):
    pid = rig.campaign()
    rig.moves(status)
    rig.say()
    rig.plays(wait(until=["running", "succeeded"]), DONE)
    _host_reads(rig, monkeypatch, {"status": "submitted"})
    assert rig.tick() == "idle"
    runs = rig.runs()
    for _ in range(3):
        rig.tick()
    assert rig.runs() == runs and _wakes(rig) == []
    assert _state(rig, pid) == {"succeeded": "finished"}.get(status, "running")


def test_an_approval_seen_by_the_wait_wakes_nobody_even_once_it_runs(rig, monkeypatch):
    rig.campaign()
    rig.moves("submitted", approval={"id": "a"})
    rig.say()
    rig.plays(wait(until=["approved"]), DONE)
    _host_reads(rig, monkeypatch, {"status": "submitted"})
    rig.tick()
    rig.moves("running")
    for _ in range(3):
        rig.tick()
    assert _wakes(rig) == []


def test_a_deadline_before_the_approval_does_not_hide_it(rig, monkeypatch):
    rig.campaign()
    _parks(rig, DONE, max_wait_seconds=10)
    assert rig.tick() == "idle"  # the model saw ``submitted``: not yet approved
    rig.moves("submitted", approval={"id": "a"})
    rig.plays(DONE)
    rig.tick()
    assert _wakes(rig) == ["campaign_approved"]


def test_a_seen_block_does_not_hide_the_next_one(rig, monkeypatch):
    _submitted_running(rig)
    _parks(rig, DONE)
    before = _wakes(rig)
    rig.moves("blocked")
    _host_reads(rig, monkeypatch, {"status": "running"})
    rig.tick()
    rig.moves("running")  # unblocked before the host recorded the block
    rig.tick()
    assert _wakes(rig) == before and rig.book.seen(AGENT) == {}
    rig.moves("blocked")
    rig.plays(DONE)
    rig.tick()
    assert _wakes(rig) == [*before, "campaign_blocked"]


def test_a_later_status_than_the_seen_one_still_wakes(rig, monkeypatch):
    _submitted_running(rig)
    _parks(rig, DONE)
    before = _wakes(rig)
    rig.moves("blocked")
    _host_reads(rig, monkeypatch, {"status": "running"})
    rig.tick()
    rig.moves("failed")
    rig.plays(DONE)
    rig.tick()
    assert _wakes(rig) == [*before, "campaign_failed"]
    rig.tick()
    assert rig.book.seen(AGENT) == {}  # a closed proposal needs no mark


def test_a_result_no_model_step_followed_still_wakes(rig):
    """The wait was answered, but the run was stopped before the model read the answer."""
    _submitted_running(rig)
    run_id = _parks(rig, DONE)
    rig.moves("failed")
    step = rig.loop._model_step
    rig.loop._model_step = lambda st, tools: (rig.loop.stop(run_id), step(st, tools))
    rig.plays(DONE)
    rig.tick()
    del rig.loop._model_step
    assert rig.log.last_state(run_id)["state"] == "stopped"
    assert rig.book.seen(AGENT) == {} and _wakes(rig)[-1] == "campaign_failed"


# -- what ends a wait, and its log ----------------------------------------------------------------


def _reads(rig, run_id):
    found = [rig.log.body(e["body_sha256"]) for e in rig.log.events(run_id) if e["kind"] == "note"]
    return [b for b in found if b.get("type") == "campaign_wait_read"]


def test_blocked_ends_an_explicit_wait(rig):
    _submitted_running(rig)
    run_id = _parks(rig, DONE, until=["succeeded"])
    rig.moves("blocked", stop_reason="unknown_frame")
    assert rig.tick() == "idle"
    (answer,) = [
        rig.log.body(e["body_sha256"])["result"]["output"]
        for e in rig.log.events(run_id)
        if e["tool_name"] == WAIT_TOOL and e["kind"] == "tool_call"
    ]
    assert answer["result"] == "status_reached"
    assert answer["campaign"]["campaign_status"] == "blocked"
    replay(rig.store, run_id, rig.registry)


def _start_wait(rig, **arguments):
    rig.plays(wait(**arguments), DONE)
    out = rig.loop.start("r", "Goal.", allowlist=["tessera_get_campaign"], limits=limits())
    assert out.state == "waiting_campaign"


def _poll(rig, seconds=15.0):
    rig.now += seconds
    return rig.loop.run("r").state


def test_parked_reads_leave_rows_when_they_change_or_end_the_wait(rig, monkeypatch):
    rig.campaign(status="running")
    _start_wait(rig, until=["succeeded"])
    for _ in range(3):
        assert _poll(rig) == "waiting_campaign"
    assert _reads(rig, "r") == []  # nothing new: counted, not logged
    replay(rig.store, "r", rig.registry)
    rig.moves("paused_delegation_lapsed")
    assert _poll(rig) == _poll(rig) == "waiting_campaign"
    replay(rig.store, "r", rig.registry)  # parked, with a row after the state row
    campaigns = dict(rig.control.campaigns)
    rig.control.campaigns.clear()
    assert _poll(rig) == _poll(rig) == "waiting_campaign"
    rig.control.campaigns.update(campaigns)
    rig.moves("succeeded")
    assert _poll(rig) == "completed"
    common = {"type": "campaign_wait_read", "campaign_id": CAMPAIGN}
    assert _reads(rig, "r") == [
        {**common, "campaign_status": "paused_delegation_lapsed", "reads": 4},
        {**common, "campaign_status": None, "refusal_code": "not_found", "reads": 2},
        {**common, "campaign_status": "succeeded", "reads": 2, "ended": "status_reached"},
    ]
    replay(rig.store, "r", rig.registry)


def test_the_policys_refusal_of_a_parked_read_is_logged(rig, monkeypatch):
    rig.campaign(status="running")
    _start_wait(rig, max_wait_seconds=60)
    sealed = AgentPolicy(agent=AGENT, project_id=PROJECT, sealed_scopes=(CAMPAIGN,))
    monkeypatch.setattr(rig.loop.router.remote, "policy", sealed)
    assert _poll(rig) == "waiting_campaign" and _poll(rig, 60.0) == "completed"
    assert [(r["refusal_code"], r.get("ended")) for r in _reads(rig, "r")] == [
        ("sealed_partition", None),
        ("sealed_partition", "deadline"),
    ]
    replay(rig.store, "r", rig.registry)


@pytest.mark.parametrize("stopped", [False, True])
def test_a_crash_after_the_last_read_row_resumes_and_replays(rig, monkeypatch, stopped):
    rig.campaign(status="running")
    _start_wait(rig)
    rig.moves("succeeded")
    _fails_once(monkeypatch, rig.loop, "_outcome_row", error=SystemExit("crash"))
    with pytest.raises(SystemExit):
        _poll(rig)
    assert len(_reads(rig, "r")) == 1
    replay(rig.store, "r", rig.registry)
    if stopped:
        rig.loop.stop("r")
    assert _poll(rig) == ("stopped" if stopped else "completed")
    replay(rig.store, "r", rig.registry)


def test_a_run_parked_by_an_older_host_replays_and_resumes(rig, monkeypatch):
    """An older host wrote no status in the wait's note and no row for a parked read."""
    rig.campaign(status="running")
    monkeypatch.setattr(rig.loop, "_log_parked_read", lambda *a: None)
    append = rig.loop.log.append

    def older(run_id, kind, *, body=None, **kw):
        if body and body.get("type") == "campaign_wait":
            body.pop("campaign_status")
        return append(run_id, kind, body=body, **kw)

    monkeypatch.setattr(rig.loop.log, "append", older)
    _start_wait(rig)
    assert "campaign_status" not in fold(rig.log, "r").campaign_wait
    assert _poll(rig) == "waiting_campaign"
    replay(rig.store, "r", rig.registry)
    monkeypatch.undo()
    assert _poll(rig) == "waiting_campaign" and len(_reads(rig, "r")) == 1  # its first row
    replay(rig.store, "r", rig.registry)
    rig.moves("succeeded")
    assert _poll(rig) == "completed"
    replay(rig.store, "r", rig.registry)


def test_the_parked_read_row_is_readable_in_the_reported_log(rig):
    _submitted_running(rig)
    _parks(rig, DONE)
    rig.moves("succeeded")
    rig.tick()
    lines = [e["line"] for _, b, _ in rig.control.reports for e in b["log"]]
    assert f"while waiting, campaign {CAMPAIGN} read as succeeded" in lines

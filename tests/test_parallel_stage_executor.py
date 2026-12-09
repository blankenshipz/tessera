"""Several routes of one campaign in flight at once in the Salad executor: fakes only.

Each route is keyed by its own attempt, so two stages of the same campaign must launch, finish,
fail and be re-adopted independently of each other. No network, nothing paid."""

import json
import sys
import time

import pytest
from test_campaign_salad_executor import FINAL, RECEIPT, Harness, item
from test_executor_restart_readopt import actions as note_actions
from test_executor_restart_readopt import executor_for as restart_executor_for
from test_executor_restart_readopt import spawned  # noqa: F401
from test_salad_executor_concurrent_routes import (
    ConcurrentControl,
    GatedRunner,
    actions,
    executor_for,
)

from tessera_control import salad_live_child
from tessera_control.campaign_salad_executor import LiveCheckRunner, RouteExitedWithoutReceipt

CAMPAIGN = "camp_1"


def stage(name, phase="route_started"):
    """One stage of the shared campaign, with attempt and route ids of its own."""
    return item(
        phase,
        attempt_id=f"att_{name}",
        route_id=f"route_{name}",
        admitted_attempt_id=f"adm_{name}",
        stage_key=f"ft-{name}",
        campaign_id=CAMPAIGN,
    )


def outcome_attempts(control):
    return [c[1] for c in control.calls if c[0] == "record_outcome"]


def test_two_stages_of_one_campaign_launch_together_and_finish_on_their_own(tmp_path):
    """Both stages start in one pass and each outcome lands on its own attempt."""
    control = ConcurrentControl(limit=2)
    control.items = [stage("a"), stage("b")]
    runner = GatedRunner()
    executor = executor_for(tmp_path, control, runner, routes=2)

    log = executor.run_once()
    runner.wait_started("route_a")
    runner.wait_started("route_b")
    assert set(executor._in_flight) == {"att_a", "att_b"}
    assert ("route_launched", "") in actions(log, "att_a")
    assert ("route_launched", "") in actions(log, "att_b")
    assert runner.receipt_dirs["route_a"] != runner.receipt_dirs["route_b"]

    # Only the second stage finishes: the first stays in flight and unrecorded.
    runner.finish(executor, "route_b")
    log = executor.run_once()
    assert ("outcome_recorded", "manifest") in actions(log, "att_b")
    assert outcome_attempts(control) == ["att_b"]
    assert set(executor._in_flight) == {"att_a"}

    runner.finish(executor, "route_a")
    log = executor.run_once()
    assert ("outcome_recorded", "manifest") in actions(log, "att_a")
    assert sorted(outcome_attempts(control)) == ["att_a", "att_b"]
    assert executor._in_flight == {} and control.rejections == []
    assert executor.fenced == {}


@pytest.mark.parametrize("failure", ["no_receipt", "runner_error"])
def test_one_stage_failing_leaves_the_other_stage_of_the_campaign_running(tmp_path, failure):
    """A stage that ends badly is recorded only against its own attempt."""
    control = ConcurrentControl(limit=2)
    control.items = [stage("a"), stage("b")]
    runner = GatedRunner()
    if failure == "no_receipt":
        runner.outcome["route_a"] = RouteExitedWithoutReceipt("inconclusive:no_receipt")
    else:
        runner.outcome["route_a"] = OSError("child could not start")
    executor = executor_for(tmp_path, control, runner, routes=2)
    executor.run_once()
    runner.wait_started("route_b")

    runner.finish(executor, "route_a")
    log = executor.run_once()
    # The failed stage is the only one with failure notes; the other is still in flight.
    assert actions(log, "att_b") == []
    assert set(executor._in_flight) == {"att_b"}
    assert "att_b" not in executor.fenced and "att_a" not in executor.fenced
    if failure == "no_receipt":
        assert ("no_receipt_reported", "") in actions(log, "att_a")
        assert [c[1] for c in control.calls if c[0] == "record_no_receipt"] == ["att_a"]
    else:
        assert actions(log, "att_a") == [("error", "OSError")]
        assert control.rejections == [("att_a", "execute", "OSError")]
    assert outcome_attempts(control) == []

    runner.finish(executor, "route_b")
    log = executor.run_once()
    assert ("outcome_recorded", "manifest") in actions(log, "att_b")
    assert outcome_attempts(control) == ["att_b"]
    assert all(r[0] == "att_a" for r in control.rejections)
    # No renewal of the surviving stage's lease was ever refused or fenced.
    assert "att_b" not in executor.fenced


# A tiny stand-in for the live-check child. Each child waits for a ``go`` file next to its own
# receipt directory, so a test can let one stage finish while the other keeps running; the
# command line is the same for every stage, as the real runner's is.
CHILD = r"""
import json, os, sys, time
receipts = sys.argv[sys.argv.index("--receipt-directory") + 1]
go = os.path.join(os.path.dirname(receipts), "go")
while not os.path.exists(go):
    time.sleep(0.02)
fd = os.open(os.path.join(receipts, "salad-live-receipt.json"),
             os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as handle:
    json.dump(json.loads(sys.argv[1]), handle)
"""


def child_runner(spawned_pids):
    """A live-check runner whose children are the stand-in, killed in teardown."""

    class Tracked(LiveCheckRunner):
        spawns = 0

        def spawn(self, *args):
            type(self).spawns += 1
            child = super().spawn(*args)
            spawned_pids.append(child.pid)
            return child

    return Tracked((sys.executable, "-c", CHILD, json.dumps(RECEIPT)), poll_seconds=0.02)


def _lay_out(tmp_path, name):
    directory = tmp_path / "work" / f"route_{name}"
    directory.mkdir(mode=0o700)
    (directory / "receipts").mkdir(mode=0o700)
    (directory / "outputs").mkdir(mode=0o700)
    return directory


def _start_children(tmp_path, runner, names):
    """Leave a live child per stage behind, as an executor that crashed would."""
    children = {}
    for name in names:
        directory = _lay_out(tmp_path, name)
        children[name] = runner.spawn(tmp_path / f"c_{name}.json", directory / "receipts", 60)
    return children


def _go(tmp_path, name):
    (tmp_path / "work" / f"route_{name}" / "go").touch()


def _run_until(h, notes, done):
    for _ in range(300):
        notes += h.executor.run_once()
        if done():
            return
        time.sleep(0.02)


def test_a_restarted_executor_adopts_both_same_campaign_children(tmp_path, spawned):  # noqa: F811
    """Two live children of one campaign are each adopted, never relaunched, and finished."""
    h = Harness(tmp_path, ConcurrentControl(limit=2))
    h.control.final = dict(FINAL)
    runner = child_runner(spawned)
    children = _start_children(tmp_path, runner, ("a", "b"))
    runner.spawns = 0
    h.executor = restart_executor_for(h, runner, concurrent=True)
    h.control.items = [stage("a", "executing"), stage("b", "executing")]

    # Adopt while both children are still running, then let them finish.
    notes = h.executor.run_once()
    adopted = [n["attempt_id"] for n in notes if n["action"] == "route_adopted"]
    assert adopted == ["att_a", "att_b"]
    assert set(h.executor._in_flight) == {"att_a", "att_b"}
    _go(tmp_path, "a")
    _go(tmp_path, "b")
    _run_until(h, notes, lambda: len(outcome_attempts(h.control)) == 2)
    assert sorted(outcome_attempts(h.control)) == ["att_a", "att_b"]
    assert runner.spawns == 0  # adopted, never relaunched
    assert all(not child.same_process() for child in children.values())
    assert "record_route_lost" not in h.names() and "guardian_stop" not in h.names()
    assert h.executor._in_flight == {}


def test_a_stage_whose_child_identity_mismatches_is_not_adopted_but_the_other_is(
    tmp_path,
    spawned,  # noqa: F811
):
    """A marker that does not match its process is refused for that stage alone."""
    h = Harness(tmp_path, ConcurrentControl(limit=2))
    h.control.final = dict(FINAL)
    runner = child_runner(spawned)
    children = _start_children(tmp_path, runner, ("a", "b"))
    runner.spawns = 0
    directory = salad_live_child.child_directory(tmp_path / "work" / "route_b" / "receipts")
    marker = json.loads((directory / salad_live_child.MARKER_NAME).read_text())
    marker["start_ticks"] += 1
    salad_live_child._write_marker(directory, marker)

    h.executor = restart_executor_for(h, runner, concurrent=True)
    h.control.items = [stage("a", "executing"), stage("b", "executing")]
    notes = h.executor.run_once()
    assert [n["attempt_id"] for n in notes if n["action"] == "route_adopted"] == ["att_a"]
    assert set(h.executor._in_flight) == {"att_a"}
    _go(tmp_path, "a")
    _run_until(h, notes, lambda: "att_a" in outcome_attempts(h.control))
    assert outcome_attempts(h.control) == ["att_a"]
    assert [n["attempt_id"] for n in notes if n["action"] == "route_adopted"] == ["att_a"]
    assert runner.spawns == 0
    assert children["b"].same_process()  # a mismatched marker never signals the process
    assert "att_a" not in h.executor.fenced and "att_b" not in h.executor.fenced
    assert note_actions(notes).count("outcome_recorded") == 1

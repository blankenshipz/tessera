"""The live-check child outlives its executor and is re-adopted on restart (ADR 0242).

A tiny real Python child stands in for ``salad_live_check --run`` (same argv tail); no
network, no live Salad, nothing paid. Every spawned process is killed in teardown."""

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest
from test_campaign_salad_executor import (
    FINAL,
    OUTPUT,
    PROFILE,
    RECEIPT,
    WORKER,
    Harness,
    item,
)

from tessera_control import campaign_salad_executor as module
from tessera_control import salad_live_child
from tessera_control.campaign_salad_executor import (
    LiveCheckRunner,
    RouteExitedWithoutReceipt,
    SaladCampaignExecutor,
)

STAND_IN = r"""
import json, os, signal, subprocess, sys, time
plan = json.load(open(sys.argv[1]))
receipts = sys.argv[sys.argv.index("--receipt-directory") + 1]
signal.signal(signal.SIGTERM, lambda *_: None)  # the live check defers SIGTERM too
assert not os.listdir(receipts), "receipt directory must be empty"
if plan.get("grandchild"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    with open(plan["grandchild"], "w") as handle:
        handle.write(str(child.pid))
sys.stdout.write(plan.get("stdout", ""))
sys.stdout.flush()
sys.stderr.write(plan.get("stderr", ""))
sys.stderr.flush()
while plan.get("go") and not os.path.exists(plan["go"]):
    time.sleep(0.02)
if plan.get("receipt") is not None:
    fd = os.open(os.path.join(receipts, "salad-live-receipt.json"),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(plan["receipt"], handle)
"""


class SimulatedCrash(BaseException):
    """Ends the executor's pass with no cleanup of its child, as a crash or kill would."""


@pytest.fixture
def spawned():
    children = []
    yield children
    for pid in children:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass


class StandIn:
    def __init__(self, base: Path, spawned: list, **plan):
        base.mkdir(parents=True, exist_ok=True)
        self.go = base / "go"
        self.plan_path = base / "plan.json"
        plan.setdefault("go", str(self.go))
        self.plan_path.write_text(json.dumps(plan))
        script = base / "stand_in.py"
        script.write_text(STAND_IN)
        self.command = (sys.executable, str(script), str(self.plan_path))
        self.spawned = spawned

    def release(self, after: float = 0.0):
        if after:
            threading.Timer(after, self.go.touch).start()
        else:
            self.go.touch()

    def runner(self, cls=LiveCheckRunner):
        outer = self

        class Tracked(cls):
            spawns = 0

            def spawn(self, *args):
                type(self).spawns += 1
                child = super().spawn(*args)
                outer.spawned.append(child.pid)
                return child

        return Tracked(self.command, poll_seconds=0.02)


def crashing(stand_in):
    holder = {}

    class Crashing(LiveCheckRunner):
        def wait(self, child, receipt_dir):
            holder["child"] = child
            raise SimulatedCrash

    runner = Crashing(stand_in.command, poll_seconds=0.02)
    original = runner.spawn

    def spawn(*args):
        child = original(*args)
        stand_in.spawned.append(child.pid)
        return child

    runner.spawn = spawn
    return runner, holder


def executor_for(h, runner, *, concurrent=False):
    if not hasattr(h, "importer"):
        h.importer = h.executor.importer
    config = h.config
    if concurrent:
        config = config.model_copy(update={"max_concurrent_paid_routes": 2})
    return SaladCampaignExecutor(
        config,
        PROFILE,
        h.control,
        worker_principal_id=WORKER,
        route_runner=runner,
        importer=h.importer,
        sleep=h.sleeps.append,
    )


def route_dir(tmp_path):
    return tmp_path / "work" / "route_1"


def lay_out(tmp_path):
    directory = route_dir(tmp_path)
    directory.mkdir(mode=0o700)
    (directory / "receipts").mkdir(mode=0o700)
    (directory / "outputs").mkdir(mode=0o700)
    return directory / "receipts"


def outcome(h):
    return [c[2] for c in h.control.calls if c[0] == "record_outcome"]


def actions(notes):
    return [n["action"] for n in notes]


def uninterrupted(tmp_path, spawned):
    stand_in = StandIn(tmp_path / "plain-plan", spawned, receipt=RECEIPT)
    stand_in.release()
    h = Harness(tmp_path / "plain")
    h.control.final = dict(FINAL)
    h.executor = executor_for(h, stand_in.runner())
    h.control.items = [item("route_started")]
    notes = h.executor.run_once()
    return h, notes


def test_a_crashed_executors_child_is_re_adopted_and_finished_identically(tmp_path, spawned):
    plain, plain_notes = uninterrupted(tmp_path, spawned)
    assert actions(plain_notes) == ["outcome_recorded"]

    stand_in = StandIn(tmp_path / "plan", spawned, receipt=RECEIPT)
    h = Harness(tmp_path / "a")
    h.control.final = dict(FINAL)
    runner, holder = crashing(stand_in)
    h.executor = executor_for(h, runner)
    h.control.items = [item("route_started")]
    with pytest.raises(SimulatedCrash):
        h.executor.run_once()
    child = holder["child"]
    h.executor = None  # the crashed executor is gone; its child is not
    assert child.same_process()
    assert os.getsid(child.pid) == child.pid and os.getpgid(child.pid) == child.pid

    restarted = stand_in.runner()
    h.executor = executor_for(h, restarted)
    h.control.items = [item("executing")]
    stand_in.release(after=0.2)
    notes = h.executor.run_once()
    assert actions(notes) == ["route_adopted", "outcome_recorded"]
    assert restarted.spawns == 0  # adopted, never relaunched
    assert not child.same_process()
    assert outcome(h) == outcome(plain) and len(outcome(h)) == 1
    assert h.control.uploaded == plain.control.uploaded == {"output.json": OUTPUT}
    assert "record_route_lost" not in h.names() and "guardian_stop" not in h.names()
    assert not (route_dir(tmp_path / "a") / "live-config.json").exists()


def test_a_dead_child_with_a_receipt_is_imported_as_a_normal_finish(tmp_path, spawned):
    h = Harness(tmp_path)
    h.control.final = dict(FINAL)
    receipts = lay_out(tmp_path)
    stand_in = StandIn(tmp_path / "plan", spawned, receipt=RECEIPT, go=None)
    runner = stand_in.runner()
    child = runner.spawn(tmp_path / "c.json", receipts, 60)
    child.popen.wait(timeout=30)
    h.executor = executor_for(h, runner)
    h.control.items = [item("executing")]
    assert actions(h.executor.run_once()) == ["outcome_recorded"]
    assert outcome(h)[0]["live_receipt"] == RECEIPT and runner.spawns == 1


def test_a_dead_child_without_a_receipt_takes_the_existing_resume_path(tmp_path, spawned):
    def resume(base, with_marker):
        h = Harness(base)
        h.control.state = dict(h.control.state, effects=[{"id": "e1", "action": "create"}])
        receipts = lay_out(base)
        stand_in = StandIn(base / "plan", spawned, go=None)
        runner = stand_in.runner()
        if with_marker:
            runner.spawn(base / "c.json", receipts, 60).popen.wait(timeout=30)
        h.executor = executor_for(h, runner)
        h.control.items = [item("executing")]
        return actions(h.executor.run_once()), h.names()

    assert resume(tmp_path / "m", True) == resume(tmp_path / "n", False)
    assert "route_adopted" not in resume(tmp_path / "o", True)[0]


def _rewrite_marker(receipts, **changes):
    directory = salad_live_child.child_directory(receipts)
    marker = json.loads((directory / salad_live_child.MARKER_NAME).read_text())
    marker.update(changes)
    salad_live_child._write_marker(directory, marker)


@pytest.mark.parametrize(
    "change",
    [
        lambda m: {"start_ticks": m["start_ticks"] + 1},
        lambda m: {"boot_id": "another-boot"},
        lambda m: {"pid": os.getpid()},
        lambda m: {"argv": [*m["argv"][:-1], "/elsewhere"]},
        lambda m: {"argv": [*m["argv"][:-3], "/other.json", *m["argv"][-2:]]},
        lambda m: {"receipt_directory": "/elsewhere"},
    ],
    ids=["start_time", "boot", "other_pid", "argv", "cmdline", "receipt_directory"],
)
def test_an_identity_mismatch_is_never_adopted(tmp_path, spawned, change):
    h = Harness(tmp_path)
    receipts = lay_out(tmp_path)
    stand_in = StandIn(tmp_path / "plan", spawned, receipt=RECEIPT)
    runner = stand_in.runner()
    child = runner.spawn(tmp_path / "c.json", receipts, 60)
    marker_path = salad_live_child.child_directory(receipts) / salad_live_child.MARKER_NAME
    _rewrite_marker(receipts, **change(json.loads(marker_path.read_text())))
    assert runner.adopt(receipts) is None
    h.executor = executor_for(h, runner)
    h.control.items = [item("executing")]
    notes = h.executor.run_once()
    assert "route_adopted" not in actions(notes) and runner.spawns == 1
    assert child.same_process()  # a mismatched marker never signals anything either


def test_an_adopted_child_past_its_deadline_has_its_group_terminated(
    tmp_path, spawned, monkeypatch
):
    monkeypatch.setattr(salad_live_child, "TERMINATE_GRACE_SECONDS", 0.3)
    h = Harness(tmp_path)
    receipts = lay_out(tmp_path)
    grandchild_file = tmp_path / "grandchild"
    stand_in = StandIn(tmp_path / "plan", spawned, receipt=RECEIPT, grandchild=str(grandchild_file))
    runner = stand_in.runner()
    child = runner.spawn(tmp_path / "c.json", receipts, 1)
    for _ in range(500):
        if grandchild_file.exists() and grandchild_file.read_text():
            break
        time.sleep(0.01)
    grandchild = int(grandchild_file.read_text())
    h.executor = executor_for(h, runner)
    h.control.items = [item("executing")]
    notes = h.executor.run_once()
    assert actions(notes)[:2] == ["route_adopted", "route_timeout"]
    assert "record_outcome" not in h.names() and runner.spawns == 1
    assert not child.same_process()
    stat = salad_live_child._proc_stat(grandchild)
    assert stat is None or stat[0] in ("Z", "X")  # the whole group, SIGTERM deferred: SIGKILL
    # The next pass finds the child gone and takes the ordinary resume path.
    assert "route_adopted" not in actions(h.executor.run_once())


def test_output_goes_to_private_files_and_only_the_stderr_class_is_read(tmp_path, spawned, caplog):
    receipts = tmp_path / "r"
    receipts.mkdir(mode=0o700)
    stand_in = StandIn(
        tmp_path / "plan",
        spawned,
        stdout='{"status": "inconclusive", "reason": "source_pin_malformed"}\n',
        stderr="Traceback secret-path\nmodule.ValueError: secret-token\n",
    )
    runner = stand_in.runner()
    child = runner.spawn(tmp_path / "c.json", receipts, 60)
    links = {fd: os.readlink(f"/proc/{child.pid}/fd/{fd}") for fd in (0, 1, 2)}
    assert links[0] == "/dev/null"
    assert links[1] == str(child.stdout_path) and links[2] == str(child.stderr_path)
    assert not any("pipe:" in link for link in links.values())
    directory = salad_live_child.child_directory(receipts)
    for name in (salad_live_child.STDOUT_NAME, salad_live_child.STDERR_NAME, "child.json"):
        assert os.stat(directory / name).st_mode & 0o777 == 0o600
    assert os.stat(directory).st_mode & 0o777 == 0o700
    marker = json.loads((directory / "child.json").read_text())
    assert marker["pid"] == child.pid and marker["argv"][-2:] == [
        "--receipt-directory",
        str(receipts),
    ]
    assert marker["deadline_at"] == pytest.approx(marker["launched_at"] + 60)
    stand_in.release()
    with caplog.at_level("WARNING"), pytest.raises(RouteExitedWithoutReceipt) as raised:
        runner.wait(child, receipts)
    assert raised.value.detail == "inconclusive:source_pin_malformed"
    assert "live check stderr: ValueError" in caplog.text
    assert "secret" not in caplog.text


def test_the_default_runner_runs_the_isolated_unchanged_live_driver():
    runner = module.subprocess_route_runner
    assert isinstance(runner, LiveCheckRunner)
    assert runner.command[1:] == ("-I", "-m", "tessera_control.salad_live_check")
    assert runner.argv(Path("/c.json"), Path("/r"))[3:] == [
        "tessera_control.salad_live_check",
        "--run",
        "--server-config",
        "/c.json",
        "--receipt-directory",
        "/r",
    ]


def test_no_second_launch_while_an_adopted_child_is_alive(tmp_path, spawned):
    stand_in = StandIn(tmp_path / "plan", spawned, receipt=RECEIPT)
    h = Harness(tmp_path)
    h.control.final = dict(FINAL)
    runner, holder = crashing(stand_in)
    h.executor = executor_for(h, runner)
    h.control.items = [item("route_started")]
    with pytest.raises(SimulatedCrash):
        h.executor.run_once()
    child = holder["child"]

    restarted = stand_in.runner()
    h.executor = executor_for(h, restarted, concurrent=True)
    h.control.items = [item("executing")]
    assert actions(h.executor.run_once()) == ["route_adopted"]  # the pass is not blocked
    for _ in range(3):
        assert "route_adopted" not in actions(h.executor.run_once())
    # Even a confused listing of the same route as startable never launches a second child.
    h.control.items = [item("route_started", attempt_id="att_2")]
    assert "refused_route_already_attempted" in actions(h.executor.run_once())
    # A route with a create effect is never re-run either (the guardian's one-use claim
    # nonce refuses a replayed create below this; covered by its own tests).
    h.control.state = dict(h.control.state, effects=[{"id": "e1", "action": "create"}])
    assert "refused_route_has_effects" in actions(h.executor.run_once())
    assert restarted.spawns == 0 and child.same_process()

    h.control.state = dict(h.control.state, effects=[])
    # The fake control keeps no phases: list nothing, so only the harvest finishes it (a
    # real control stops listing the attempt as executing once its outcome is recorded).
    h.control.items = []
    stand_in.release()
    for _ in range(500):
        if not child.same_process():
            break
        time.sleep(0.01)
    notes = h.executor.run_once()
    for _ in range(100):
        if "outcome_recorded" in actions(notes):
            break
        time.sleep(0.02)
        notes = h.executor.run_once()
    assert "outcome_recorded" in actions(notes)
    assert len(outcome(h)) == 1 and restarted.spawns == 0


def test_a_runner_without_adoption_resumes_as_before(tmp_path, spawned):
    h = Harness(tmp_path)
    receipts = lay_out(tmp_path)
    StandIn(tmp_path / "plan", spawned, receipt=RECEIPT).runner().spawn(
        tmp_path / "c.json", receipts, 60
    )
    h.control.items = [item("executing")]
    assert "route_adopted" not in actions(h.executor.run_once())  # plain function runner

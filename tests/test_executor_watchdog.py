"""ADR 0283: the Salad executor exits (1, restarted) when it can no longer do its work.

Unit tests of ``ServiceWatchdog`` (counters, reset, descriptor exhaustion, exit code), the
shared service loop's health-write hook, the executor's heartbeat and work hooks, ``main``'s
wiring, and one real subprocess that runs out of descriptors and must exit 1 promptly even
with a non-daemon thread still running."""

from __future__ import annotations

import errno
import json
import socket
import sqlite3
import subprocess
import sys
import textwrap
import urllib.error
from pathlib import Path

import pytest
from test_campaign_salad_executor import FakeControl, Harness

from tessera_control import campaign_salad_executor as module
from tessera_control import exit_codes, store
from tessera_worker import service_watchdog
from tessera_worker.service_loop import run_service
from tessera_worker.service_watchdog import ServiceWatchdog, descriptor_exhaustion

REPO = Path(__file__).resolve().parents[1]


class Exited(BaseException):
    """Stands in for ``os._exit`` in tests (a BaseException, so no ``except Exception`` eats it)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _raise_exit(code):
    raise Exited(code)


def watchdog(capsys=None, *, n=3, exhaustion=None, notify=None):
    kwargs = {}
    if exhaustion is not None:
        kwargs["exhaustion"] = exhaustion
    return ServiceWatchdog(
        name="svc",
        max_consecutive_failures=n,
        exit=_raise_exit,
        notify=notify or (lambda message: None),
        **kwargs,
    )


def exit_lines(text):
    return [json.loads(line) for line in text.splitlines() if '"watchdog_exit"' in line]


# -- ServiceWatchdog ---------------------------------------------------------------------------


def test_n_consecutive_failures_exit_1_with_one_json_line(capsys):
    dog = watchdog(n=3)
    dog.failed("health", OSError(errno.EIO, "io"))
    dog.failed("health", OSError(errno.EIO, "io"))
    with pytest.raises(Exited) as raised:
        dog.failed("health", OSError(errno.EIO, "io"))
    assert raised.value.code == 1 and raised.value.code != exit_codes.CONFIG_REFUSED
    (line,) = exit_lines(capsys.readouterr().out)
    assert line["action"] == "watchdog_exit" and line["reason"] == "health_failed_consecutively"
    assert line["consecutive"] == 3 and line["exit_code"] == 1 and line["error_class"] == "OSError"


def test_a_success_resets_its_own_counter_only():
    dog = watchdog(n=3)
    for _ in range(2):
        dog.failed("health")
        dog.failed("heartbeat")
    dog.succeeded("health")
    dog.failed("health")
    dog.failed("health")  # 2 in a row after the reset: still running
    assert dog.tripped is None
    with pytest.raises(Exited):
        dog.failed("heartbeat")  # the heartbeat counter was not reset by a health success
    assert dog.tripped["reason"] == "heartbeat_failed_consecutively"


def test_a_lock_wait_that_ran_out_is_not_a_heartbeat_failure():
    dog = watchdog(n=2)
    for _ in range(10):
        dog.failed("heartbeat", sqlite3.OperationalError("database is locked"))
    assert dog.tripped is None and dog.consecutive["heartbeat"] == 0


# A refusal a restart cannot fix neither adds to nor resets the count (ADR 0283).


@pytest.mark.parametrize(
    "error",
    [
        store.Forbidden("Unauthorized"),
        store.Forbidden("Worker is retired."),
        store.Conflict("Lease epoch is stale."),
        store.NotFound("Execution lease not found."),
        urllib.error.HTTPError("http://control.invalid/v1", 401, "Unauthorized", None, None),
        urllib.error.HTTPError("http://control.invalid/v1", 403, "Forbidden", None, None),
    ],
    ids=["forbidden", "retired", "conflict", "not-found", "http-401", "http-403"],
)
def test_a_run_of_refusals_longer_than_n_does_not_exit(error):
    dog = watchdog(n=3)
    for _ in range(20):
        dog.failed("heartbeat", error)
        dog.failed("health", error)
    assert dog.tripped is None
    assert dog.consecutive == {"health": 0, "heartbeat": 0}
    assert dog.refused == {"health": 20, "heartbeat": 20}


def test_refusals_between_real_failures_neither_add_nor_reset(capsys):
    dog = watchdog(n=3)
    dog.failed("heartbeat", OSError(errno.EIO, "io"))
    dog.failed("heartbeat", store.Forbidden("Unauthorized"))
    dog.failed("heartbeat", sqlite3.OperationalError("disk I/O error"))
    for _ in range(10):
        dog.failed("heartbeat", store.Conflict("fenced"))
    assert dog.consecutive["heartbeat"] == 2 and dog.tripped is None
    with pytest.raises(Exited) as raised:
        dog.failed("heartbeat", TimeoutError("write timed out"))  # third real failure
    assert raised.value.code == 1
    (line,) = exit_lines(capsys.readouterr().out)
    assert line["reason"] == "heartbeat_failed_consecutively" and line["consecutive"] == 3


def test_only_a_success_resets_after_refusals():
    dog = watchdog(n=3)
    dog.failed("heartbeat", OSError(errno.EIO, "io"))
    dog.failed("heartbeat", OSError(errno.EIO, "io"))
    dog.failed("heartbeat", store.Forbidden("Unauthorized"))
    dog.succeeded("heartbeat")
    dog.failed("heartbeat", OSError(errno.EIO, "io"))
    dog.failed("heartbeat", OSError(errno.EIO, "io"))
    assert dog.tripped is None and dog.consecutive["heartbeat"] == 2


def test_a_refusal_wrapping_a_real_failure_still_counts():
    dog = watchdog(n=2)
    for _ in range(2):
        try:
            try:
                raise sqlite3.OperationalError("disk I/O error")
            except sqlite3.OperationalError as inner:
                raise store.Forbidden("Unauthorized") from inner
        except store.Forbidden as outer:
            error = outer
        if dog.consecutive["heartbeat"] == 1:
            with pytest.raises(Exited):
                dog.failed("heartbeat", error)
        else:
            dog.failed("heartbeat", error)
    assert dog.tripped["reason"] == "heartbeat_failed_consecutively"


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.EIO, "io"),
        sqlite3.OperationalError("disk I/O error"),
        TimeoutError("write timed out"),
        PermissionError(errno.EACCES, "Permission denied"),
        RuntimeError("anything else"),
        urllib.error.HTTPError("http://control.invalid/v1", 503, "Unavailable", None, None),
    ],
    ids=["oserror", "operational", "timeout", "eacces", "runtime", "http-503"],
)
def test_real_failures_still_exit_after_n(error):
    assert service_watchdog.refusal(error) is None
    dog = watchdog(n=3)
    dog.failed("heartbeat", error)
    dog.failed("heartbeat", error)
    with pytest.raises(Exited) as raised:
        dog.failed("heartbeat", error)
    assert raised.value.code == 1 and dog.refused["heartbeat"] == 0


def test_descriptor_exhaustion_still_exits_at_once_even_inside_a_refusal():
    dog = watchdog(n=100)
    try:
        try:
            raise OSError(errno.EMFILE, "Too many open files")
        except OSError as inner:
            raise store.Forbidden("Unauthorized") from inner
    except store.Forbidden as outer:
        with pytest.raises(Exited) as raised:
            dog.failed("heartbeat", outer)
    assert raised.value.code == 1 and dog.tripped["reason"] == "descriptors_exhausted"


def test_exit_code_2_is_refused():
    with pytest.raises(ValueError, match="not restarted"):
        ServiceWatchdog(name="svc", exit_code=2)
    with pytest.raises(ValueError):
        ServiceWatchdog(name="svc", max_consecutive_failures=0)


@pytest.mark.parametrize("number", [errno.EMFILE, errno.ENFILE])
def test_out_of_descriptors_exits_at_once(capsys, number):
    dog = watchdog(n=100)
    with pytest.raises(Exited) as raised:
        dog.failed("health", OSError(number, "Too many open files"))
    assert raised.value.code == 1
    (line,) = exit_lines(capsys.readouterr().out)
    assert line["reason"] == "descriptors_exhausted"
    assert line["detail"] == errno.errorcode[number]


def test_exhaustion_is_found_in_the_cause_chain():
    try:
        try:
            raise OSError(errno.EMFILE, "Too many open files")
        except OSError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert descriptor_exhaustion(outer) == "EMFILE"


def test_sqlite_cannot_open_counts_as_exhaustion_only_near_the_soft_limit():
    error = sqlite3.OperationalError("unable to open database file")
    assert (
        descriptor_exhaustion(error, count=lambda: 1020, limit=lambda: 1024)
        == "sqlite_cannot_open_near_fd_limit"
    )
    assert descriptor_exhaustion(error, count=lambda: 40, limit=lambda: 1024) is None

    def no_fd_left():
        raise OSError(errno.EMFILE, "Too many open files")

    assert descriptor_exhaustion(error, count=no_fd_left, limit=lambda: 1024) == "EMFILE"
    assert descriptor_exhaustion(sqlite3.OperationalError("database is locked")) is None
    assert descriptor_exhaustion(None) is None


def test_sqlite_cannot_open_far_from_the_limit_is_an_ordinary_failure():
    dog = watchdog(n=2, exhaustion=lambda error: None)
    dog.failed("heartbeat", sqlite3.OperationalError("unable to open database file"))
    assert dog.tripped is None
    with pytest.raises(Exited):
        dog.failed("heartbeat", sqlite3.OperationalError("unable to open database file"))


def test_observe_ignores_ordinary_errors():
    dog = watchdog(n=1)
    assert dog.observe(ValueError("x"), "work") is False
    assert dog.observe(None) is False
    assert dog.tripped is None


def test_health_success_notifies_systemd_ready_once_then_watchdog(tmp_path, monkeypatch):
    path = tmp_path / "notify.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    server.bind(str(path))
    server.settimeout(2)
    monkeypatch.setenv("NOTIFY_SOCKET", str(path))
    try:
        dog = ServiceWatchdog(name="svc", exit=_raise_exit)
        dog.succeeded("heartbeat")  # heartbeats never notify
        dog.succeeded("health")
        dog.succeeded("health")
        assert server.recv(64) == b"READY=1\nWATCHDOG=1"
        assert server.recv(64) == b"WATCHDOG=1"
    finally:
        server.close()


def test_sd_notify_without_a_socket_sends_nothing():
    assert service_watchdog.sd_notify(b"WATCHDOG=1", environ={}) is False


# -- service loop -----------------------------------------------------------------------------


def test_run_service_exits_after_n_failed_health_writes(tmp_path, capsys):
    dog = watchdog(n=3)
    steps = []
    with pytest.raises(Exited) as raised:
        run_service(
            step=lambda: steps.append(1),
            interval=0,
            once=False,
            max_cycles=50,
            health_file=tmp_path / "missing-directory" / "health.json",
            name="svc",
            watchdog=dog,
        )
    assert raised.value.code == 1
    # The first write before any step, then one after each of the first two steps.
    assert len(steps) == 2
    out = capsys.readouterr().out
    assert out.count('"health_write_failed"') == 3 and len(exit_lines(out)) == 1


def test_run_service_resets_on_a_successful_health_write(tmp_path):
    dog = watchdog(n=2)
    dog.failed("health")
    run_service(
        step=lambda: None,
        interval=0,
        once=True,
        health_file=tmp_path / "health.json",
        name="svc",
        watchdog=dog,
    )
    assert dog.consecutive["health"] == 0 and dog.tripped is None


def test_run_service_exits_on_a_step_out_of_descriptors(tmp_path):
    def step():
        raise OSError(errno.EMFILE, "Too many open files")

    with pytest.raises(Exited):
        run_service(
            step=step,
            interval=0,
            once=True,
            health_file=None,
            name="svc",
            watchdog=watchdog(n=100),
        )


# -- the executor -----------------------------------------------------------------------------


def test_executor_heartbeat_failures_trip_and_a_success_resets(tmp_path, capsys):
    h = Harness(tmp_path)
    h.executor.watchdog = dog = watchdog(n=3, exhaustion=lambda error: None)
    h.control.items = []
    h.control.heartbeat_error = sqlite3.OperationalError("unable to open database file")
    h.executor.run_once()
    h.executor.run_once()
    assert dog.consecutive["heartbeat"] == 2
    h.control.heartbeat_error = None
    h.executor.run_once()
    assert dog.consecutive["heartbeat"] == 0
    h.control.heartbeat_error = sqlite3.OperationalError("unable to open database file")
    h.executor.run_once()
    h.executor.run_once()
    with pytest.raises(Exited) as raised:
        h.executor.run_once()
    assert raised.value.code == 1
    (line,) = exit_lines(capsys.readouterr().out)
    assert line["reason"] == "heartbeat_failed_consecutively"


def test_executor_keeps_running_and_logging_on_a_refused_credential(tmp_path):
    h = Harness(tmp_path)
    h.executor.watchdog = dog = watchdog(n=2, exhaustion=lambda error: None)
    h.control.items = []
    h.control.heartbeat_error = store.Forbidden("Unauthorized")
    for _ in range(6):
        h.executor.run_once()
    assert dog.tripped is None and dog.consecutive["heartbeat"] == 0
    assert dog.refused["heartbeat"] == 6


def test_keepalive_refusals_do_not_count():
    class Control:
        error = store.Forbidden("Unauthorized")

        def heartbeat(self):
            raise self.error

    dog = watchdog(n=2)
    keepalive = module._Keepalive(Control(), {}, 60, None, dog)
    for _ in range(5):
        keepalive.beat()
    assert dog.tripped is None and keepalive.heartbeat_failures == ["Forbidden"] * 5


def test_executor_work_unavailable_out_of_descriptors_exits_at_once(tmp_path):
    class NoFds(FakeControl):
        def work(self):
            raise OSError(errno.EMFILE, "Too many open files")

    h = Harness(tmp_path, NoFds())
    h.executor.watchdog = dog = watchdog(n=100)
    with pytest.raises(Exited):
        h.executor.run_once()
    assert dog.tripped["reason"] == "descriptors_exhausted" and dog.tripped["kind"] == "work"


def test_executor_work_unavailable_for_another_reason_keeps_running(tmp_path):
    class Busy(FakeControl):
        def work(self):
            raise sqlite3.OperationalError("database is locked")

    h = Harness(tmp_path, Busy())
    h.executor.watchdog = dog = watchdog(n=2)
    for _ in range(5):
        h.executor.run_once()
    assert dog.tripped is None


def test_keepalive_thread_heartbeats_report_to_the_watchdog():
    class Control:
        error = OSError(errno.EIO, "io")

        def heartbeat(self):
            if self.error:
                raise self.error

    dog = watchdog(n=5)
    keepalive = module._Keepalive(Control(), {}, 60, None, dog)
    keepalive.beat()
    keepalive.beat()
    assert dog.consecutive["heartbeat"] == 2
    keepalive.control.error = None
    keepalive.beat()
    assert dog.consecutive["heartbeat"] == 0


def test_main_wires_the_configured_watchdog_and_exits_1(tmp_path, monkeypatch, capsys):
    h = Harness(tmp_path)
    h.control.items = []
    (tmp_path / "state").mkdir(mode=0o700)
    config = h.config.model_copy(
        update={
            "poll_seconds": 0.01,
            "state_dir": tmp_path / "state",
            "watchdog_max_consecutive_failures": 2,
        }
    )
    monkeypatch.setattr(module, "load_config", lambda path: config)
    monkeypatch.setattr(module, "build_executor", lambda config: h.executor)
    built = []

    def make(**kwargs):
        dog = ServiceWatchdog(**kwargs, exit=_raise_exit)
        built.append(dog)
        return dog

    monkeypatch.setattr(module, "ServiceWatchdog", make)
    health = tmp_path / "missing-directory" / "health.json"
    try:
        with pytest.raises(Exited) as raised:
            module.main(["--config", "x", "--max-cycles", "20", "--health-file", str(health)])
    finally:
        module.maintenance_lock._release_process_locks()
    assert raised.value.code == exit_codes.RUNTIME_FAILURE == 1
    assert built[0].max_consecutive_failures == 2
    (line,) = exit_lines(capsys.readouterr().out)
    assert line["service"] == "campaign-salad-executor"


def test_watchdog_setting_is_bounded(tmp_path):
    h = Harness(tmp_path)
    assert h.config.watchdog_max_consecutive_failures == 6
    data = h.config.model_dump(by_alias=True)
    for bad in (0, 1, 1001):
        with pytest.raises(ValueError):
            module.ExecutorConfig.model_validate(dict(data, watchdog_max_consecutive_failures=bad))


@pytest.mark.skipif(sys.platform != "linux", reason="needs Linux descriptor limits")
def test_a_real_process_out_of_descriptors_exits_1_despite_a_running_thread(tmp_path):
    """No fakes: lower the soft limit, leak files, and the default ``os._exit`` ends the process
    (a non-daemon thread would otherwise keep it alive) with code 1 and one JSON line."""
    script = textwrap.dedent(
        """
        import resource, sqlite3, sys, threading, time
        from tessera_worker.service_watchdog import ServiceWatchdog
        hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, hard))
        threading.Thread(target=time.sleep, args=(60,)).start()  # non-daemon
        dog = ServiceWatchdog(name="probe", max_consecutive_failures=100)
        held = []
        while True:
            try:
                held.append(sqlite3.connect(sys.argv[1]))
                held[-1].execute("SELECT 1")
            except sqlite3.OperationalError as error:
                dog.failed("heartbeat", error)
            except OSError as error:
                dog.failed("health", error)
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "db.sqlite3")],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PYTHONPATH": str(REPO / "src"), "PATH": "/usr/bin:/bin"},
    )
    assert completed.returncode == 1, completed.stderr[-2000:]
    (line,) = exit_lines(completed.stdout)
    assert line["reason"] == "descriptors_exhausted"


@pytest.mark.parametrize(
    "unit", ["tessera-salad-executor.service", "tessera-salad-executor@.service"]
)
def test_the_executor_units_restart_a_watchdog_exit_and_have_descriptor_headroom(unit):
    lines = (REPO / "deploy" / "systemd" / unit).read_text().splitlines()
    directives = [line for line in lines if line and not line.startswith("#")]
    assert "Restart=on-failure" in directives
    assert "RestartPreventExitStatus=2" in directives  # the watchdog exits 1, never 2
    assert "KillMode=process" in directives  # route children outlive a watchdog exit
    assert "LimitNOFILE=4096" in directives
    assert not [line for line in directives if line.startswith("WatchdogSec")]

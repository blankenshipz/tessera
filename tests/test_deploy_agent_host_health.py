"""``health:agents`` is about the agent host itself, although the plan's check asks the control
plane: a refused start fails the deploy while the control plane is healthy."""

from __future__ import annotations

import subprocess
import sys

import pytest
from test_deploy_upgrade import Fakes
from test_deploy_upgrade_running_code import UNITS, agent_host, host, upgrade, write

from tessera_agent import agent_supervisor
from tessera_control import deploy_service_state, deploy_upgrade

AGENTS = UNITS["agents"]
__all__ = ["host"]  # the fixture


def refuse(host, *, state="failed", status=78):
    """The unit's process ends right after ``systemctl start`` returned 0."""

    def on_start(name):
        if name == AGENTS:
            host.units[name].update(pid=0, down=state, exit=status)

    host.on_start = on_start


def hang(host):
    """The process runs and has not finished its start-up checks."""

    def on_start(name):
        if name == AGENTS:
            write(host.proc / str(host.units[name]["pid"]) / "comm", "python\n")

    host.on_start = on_start


def short_wait(plan):
    """A health wait that ends at the first look."""
    services = [s.model_copy(update={"health_wait_seconds": 0}) for s in plan.services]
    return plan.model_copy(update={"services": services})


def step(document, name):
    return next(row for row in document["steps"] if row["step"] == name)


def resume(host, plan, document, point, probe=None):
    receipt = deploy_upgrade.write_receipt(plan, document)
    host.calls.clear()
    return deploy_upgrade.resume_upgrade(
        plan,
        receipt,
        point,
        runner=host.runner,
        probe=probe or Fakes().probe,
        sleep=lambda _s: None,
        inspector=host.inspector,
    )


def test_a_ready_agent_host_passes(host):
    _path, plan = agent_host(host)
    document = upgrade(host, plan)
    assert document["result"] == "ok", document["steps"]
    assert step(document, "health:agents")["detail"] == "healthy; agent host ready"
    assert step(document, "health:control")["detail"] == "healthy"
    assert document["pre_deploy_health"]["agents"] == {
        "healthy": True,
        "reason": "agent host running",
    }


@pytest.mark.parametrize(
    "fault,expected",
    [
        (refuse, "is not running (failed, exit status 78: start refused, see its journal)"),
        (lambda h: refuse(h, state="activating", status=1), "(activating, exit status 1)"),
        (lambda h: refuse(h, state="inactive", status=0), "is not running (inactive)"),
        (hang, "has not reported a completed start"),
    ],
)
def test_a_healthy_control_plane_does_not_hide_the_agent_host(host, fault, expected):
    _path, plan = agent_host(host)
    fault(host)
    document = upgrade(host, short_wait(plan))
    assert document["failed_step"] == "health:agents" and document["result"] == "failed"
    assert expected in step(document, "health:agents")["detail"]
    assert step(document, "health:control")["ok"]


def test_the_wait_goes_on_until_the_host_is_ready(host):
    _path, plan = agent_host(host)
    hang(host)
    waits = []

    def sleep(_seconds):
        waits.append(1)
        if len(waits) == 3:
            write(host.proc / str(host.units[AGENTS]["pid"]) / "comm", "agents-ready\n")

    document = deploy_upgrade.run_upgrade(
        plan,
        execute=True,
        runner=host.runner,
        probe=Fakes().probe,
        sleep=sleep,
        inspector=host.inspector,
    )
    # Three waits until the host is ready, then five two-second polls of the 10 s stability watch.
    assert document["result"] == "ok" and len(waits) == 8


def test_a_host_stopped_before_the_deploy_still_has_to_start(host):
    _path, plan = agent_host(host)
    host.units[AGENTS]["pid"] = 0
    refuse(host)
    document = upgrade(host, short_wait(plan))
    assert document["pre_deploy_health"]["agents"]["healthy"] is False
    assert document["failed_step"] == "health:agents"


def test_a_resumed_health_check_reads_the_host_and_restarts_nothing(host):
    _path, plan = agent_host(host)
    plan = short_wait(plan)
    refuse(host)
    failed = upgrade(host, plan)
    again = resume(host, plan, failed, "health:agents")
    assert again["failed_step"] == "health:agents" and host.did() == []

    host.on_start = lambda name: None
    host.start(AGENTS, host.now)  # by hand, after the fix
    done = resume(host, plan, again, "health:agents")
    assert done["result"] == "ok", done["steps"]
    assert not any(name.startswith("start") for name in host.did())


def test_a_resumed_restart_needs_the_host_stopped_not_the_control_plane(host):
    _path, plan = agent_host(host)
    plan = short_wait(plan)
    real = host.runner

    def runner(argv, timeout):
        return (1, "") if argv == ["systemctl", "start", AGENTS] else real(argv, timeout)

    host.runner = runner
    failed = upgrade(host, plan)
    assert failed["failed_step"] == "restart:agents"
    host.runner = real
    host.start(AGENTS, host.now)
    with pytest.raises(deploy_upgrade.ResumeRefused, match="agents is not known to be stopped"):
        resume(host, plan, failed, "restart:agents")
    host.units[AGENTS]["pid"] = 0
    done = resume(host, plan, failed, "restart:agents")
    assert done["result"] == "ok", done["steps"]
    assert host.did() == ["start tessera-agents"]


def halted_at_restart(host, plan, unit=AGENTS):
    """A deploy whose ``systemctl start`` of ``unit`` failed: that unit is still stopped."""
    real = host.runner
    start = ["systemctl", "start", unit]
    host.runner = lambda argv, timeout: (1, "") if argv == start else real(argv, timeout)
    failed = upgrade(host, plan)
    host.runner = real
    assert failed["failed_step"].startswith("restart:"), failed["steps"]
    return failed


def unreadable(host, unit, answer=(1, "")):
    """``systemctl show`` of ``unit`` gives ``answer``; returns the working query."""
    real = host.query
    host.query = lambda argv, timeout: answer if unit in argv else real(argv, timeout)
    return real


def refused(host, plan, failed, point, match):
    with pytest.raises(deploy_upgrade.ResumeRefused, match=match):
        resume(host, plan, failed, point)
    assert host.calls == []


@pytest.mark.parametrize(
    "answer",
    [(1, ""), (124, ""), (0, ""), (0, "LoadState=loaded\nActiveState=inactive\n")],
)
def test_a_resume_refuses_an_agent_host_it_cannot_read(host, answer):
    _path, plan = agent_host(host)
    failed = halted_at_restart(host, plan)
    real = unreadable(host, AGENTS, answer)
    refused(host, plan, failed, "restart:agents", "cannot show tessera-agents.service")
    host.query = real
    assert resume(host, plan, failed, "restart:agents")["result"] == "ok"


@pytest.mark.parametrize(
    "state,live",
    [
        ("deactivating", True),
        ("activating", True),
        ("active", True),
        ("reloading", True),
        ("failed", True),
        ("deactivating", False),
        ("activating", False),  # waits for an automatic restart
        ("maintenance", False),
    ],
)
def test_a_resume_refuses_an_agent_host_that_is_not_settled(host, state, live):
    _path, plan = agent_host(host)
    failed = halted_at_restart(host, plan)
    if live:
        host.start(AGENTS, host.now)
    host.units[AGENTS].update(state=state, down=state)
    process = "main process" if live else "no main process"
    refused(host, plan, failed, "restart:agents", f"is {state}, {process}")


@pytest.mark.parametrize("state", ["inactive", "failed"])
def test_a_resume_restarts_a_stopped_agent_host(host, state):
    _path, plan = agent_host(host)
    failed = halted_at_restart(host, plan)
    host.units[AGENTS].update(pid=0, down=state)
    done = resume(host, plan, failed, "restart:agents")
    assert done["result"] == "ok", done["steps"]
    assert host.did() == ["start tessera-agents"]


def custom_host(host, monkeypatch):
    monkeypatch.setitem(UNITS, "agents", "research-host.service")
    _path, plan = agent_host(host)
    return plan, UNITS["agents"]


def test_a_resume_refuses_a_unit_that_may_be_an_agent_host(host, monkeypatch):
    plan, unit = custom_host(host, monkeypatch)
    failed = halted_at_restart(host, plan, unit)
    host.start(unit, host.now)
    real = unreadable(host, unit)
    refused(host, plan, failed, "restart:agents", "research-host.service, which may be an agent")
    host.query = real
    refused(host, plan, failed, "restart:agents", "research-host.service is active")
    host.units[unit]["pid"] = 0
    assert resume(host, plan, failed, "restart:agents")["result"] == "ok"


def test_an_unreadable_unit_the_resume_does_not_restart_is_no_reason_to_refuse(host):
    _path, plan = agent_host(host)
    failed = halted_at_restart(host, plan)
    unreadable(host, UNITS["control"])
    again = resume(host, plan, failed, "restart:agents")  # no ResumeRefused
    assert again["resume"]["from_step"] == "restart:agents"


def test_other_services_still_answer_with_their_own_health_check(host):
    _path, plan = agent_host(host)
    failed = halted_at_restart(host, plan, UNITS["local-control"])
    refused(host, plan, failed, "restart:local-control", "local-control reports healthy")

    def probe(health, **_):
        local = health.path.endswith("/local-control")
        return not local or "start tessera-local-control" in host.did(), "probed"

    done = resume(host, plan, failed, "restart:local-control", probe)
    assert done["result"] == "ok", done["steps"]
    assert host.did() == ["start tessera-local-control", "start tessera-agents"]


def test_a_resume_past_the_agent_host_checks_it_again(host):
    _path, plan = agent_host(host)
    order = {service.name: service for service in plan.services}
    services = [order[name] for name in ("control", "agents", "local-control")]
    plan = short_wait(plan.model_copy(update={"services": services}))
    real = host.runner
    local = ["systemctl", "start", UNITS["local-control"]]
    host.runner = lambda argv, timeout: (1, "") if argv == local else real(argv, timeout)
    failed = upgrade(host, plan)
    assert failed["failed_step"] == "restart:local-control"
    host.runner = real
    host.units[AGENTS].update(pid=0, down="failed", exit=78)

    def probe(health, **_):
        return not health.path.endswith("/local-control"), "probed"

    again = resume(host, plan, failed, "restart:local-control", probe)
    assert again["failed_step"] == "health:agents" and host.did() == []


def test_services_put_back_unchanged_need_only_a_running_host(host):
    """The release put back may not report a completed start."""
    _path, plan = agent_host(host)
    hang(host)

    def broken_backup(*_a, **_k):
        raise ValueError("size bound exceeded")

    document = deploy_upgrade.run_upgrade(
        short_wait(plan),
        execute=True,
        runner=host.runner,
        probe=Fakes().probe,
        sleep=lambda _s: None,
        backup=broken_backup,
        inspector=host.inspector,
    )
    assert document["failed_step"] == "backup"
    assert "start tessera-agents" in host.did()
    assert step(document, "restore-services")["ok"]


def test_a_host_that_cannot_be_read_is_not_healthy(host):
    _path, plan = agent_host(host)
    hosts = deploy_service_state.AgentHosts(plan, host.inspector)
    assert hosts.names == {"agents"}
    hosts.inspector = deploy_service_state.Inspector(lambda argv, timeout: (1, ""))
    services = {service.name: service for service in plan.services}
    assert hosts.ready(services["control"]) is None
    healthy, reason = hosts.ready(services["agents"])
    assert not healthy and "systemctl cannot show" in reason


# -- what the agent host reports ---------------------------------------------------------------


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="no /proc/self/comm")
def test_a_real_process_reports_through_its_name():
    code = "from tessera_agent.agent_supervisor import report_ready as r\nr()\nprint(1, flush=True)"
    child = subprocess.Popen(
        [sys.executable, "-c", code + "\ninput()"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        assert child.stdout.readline() == b"1\n"
        name = deploy_service_state.Inspector().process_name(child.pid)
        assert name == deploy_service_state.AGENT_HOST_READY_NAME
    finally:
        child.communicate(b"\n")
    assert deploy_service_state.Inspector().process_name(child.pid) is None


def test_a_refused_start_reports_nothing(tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(agent_supervisor, "report_ready", lambda: said.append(1))
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    argv = ["serve", "--agents-dir", str(tmp_path), "--state-dir", str(tmp_path / "state")]
    argv += ["--manifest", str(tmp_path / "m.json"), "--control-url", "http://127.0.0.1:1"]
    assert agent_supervisor.main([*argv, "--destination", "agents.local"]) == 78
    assert said == []

"""``deploy-upgrade`` ends only when every running service runs the installed release: the release
is installed before the restart, and each process is newer than the code installed for it."""

from __future__ import annotations

import itertools
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_deploy_upgrade import Fakes, make_plan, steps

from tessera_control import (
    deploy_request,
    deploy_service_state,
    deploy_upgrade,
    deploy_upgrade_services,
)
from tessera_control import deploy_venv_identity as identity
from tessera_control.deploy_check import Finding
from tessera_control.deploy_upgrade_plan import load_plan
from tessera_control.trusted_files import trust_problem

NOW = 1_800_000_000.0
BOOTED = NOW - 1_000_000
HZ = os.sysconf("SC_CLK_TCK")
AGENT_HOST = "-m tessera_agent.agent_supervisor serve --manifest"


def write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class Host:
    """A systemd host: units, processes, virtualenvs and a clock, all in ``tmp_path``.

    ``runner`` is what the upgrade runs (systemctl start/stop, pip, the manifest command) and
    ``query`` what it reads (systemctl show, list-units)."""

    def __init__(self, tmp_path):
        self.root, self.now, self.units, self.calls = tmp_path, NOW, {}, []
        self.source = tmp_path / "checkout"
        self.release("new")
        self.proc = tmp_path / "proc"
        self.proc.mkdir()
        self.next_pid = 100
        self.on_start = lambda name: None
        self.manifest = {"tools": [{"name": "a"}]}
        self.manifest_exit = 0

    def release(self, text):
        write(self.source / "src" / "tessera_control" / "__init__.py", f"RELEASE = {text!r}\n")

    def venv(self, name="venv", text="old", age=5000):
        root = self.root / name
        write(root / "pyvenv.cfg", "version = 3.12\n")
        write(root / "bin" / "python").chmod(0o755)
        self.install(root, text, at=self.now - age)
        return root

    def install(self, venv, text, at=None):
        site = venv / "lib" / "python3.12" / "site-packages"
        files = [write(site / "tessera_control" / "__init__.py", f"RELEASE = {text!r}\n")]
        files.append(write(site / "tessera_control-1.0.dist-info" / "RECORD"))
        for path in files:
            os.utime(path, (at or self.now,) * 2)

    def unit(self, name, venv, *, command="-m tessera_control.cli serve", started=None):
        self.units[name] = {"venv": venv, "command": command, "pid": 0, "down": "inactive"}
        self.start(name, started if started is not None else self.now - 1000)

    def start(self, name, at):
        self.next_pid += 1
        unit = self.units[name]
        unit.update(pid=self.next_pid, state="active", exit=0)
        ready = "agent_supervisor" in unit["command"]
        write(self.proc / str(unit["pid"]) / "comm", "agents-ready\n" if ready else "python\n")
        ticks = int((at - BOOTED) * HZ)
        fields = " ".join(["S", *["0"] * 18, str(ticks), "0"])
        write(self.proc / str(unit["pid"]) / "stat", f"{unit['pid']} (a b) c) {fields}")

    def query(self, argv, timeout):
        write(self.proc / "uptime", f"{self.now - BOOTED:.2f} 1.0\n")
        argv = [word for word in argv if word != "sudo"]
        if argv[1] == "list-units":
            names = [n for n, u in self.units.items() if u["pid"]]
            return 0, "".join(f"{n} loaded active running A unit\n" for n in names)
        unit = self.units.get(argv[2])
        if unit is None:
            return 0, "LoadState=not-found\nActiveState=inactive\nMainPID=0\n"
        python = f"{unit['venv']}/bin/python"
        return 0, (
            f"MainPID={unit['pid']}\n"
            f"ExecStart={{ path={python} ; argv[]={python} {unit['command']} ; "
            "ignore_errors=no ; }"
            f"\nLoadState=loaded\nActiveState={unit['state'] if unit['pid'] else unit['down']}\n"
            f"ExecMainStatus={unit['exit']}\n"
        )

    def runner(self, argv, timeout):
        self.calls.append(list(argv))
        self.now += 1
        if argv[0] == "systemctl":
            if argv[1] == "start":
                self.start(argv[2], self.now)
                self.on_start(argv[2])
            else:
                self.units[argv[2]]["pid"] = 0
        elif "pip" in argv and "install" in argv:
            self.install(self.root / argv[0].split("/")[-3], "new")
            self.now += 1
        elif "manifest" in argv:
            if self.manifest_exit:
                return self.manifest_exit, ""
            with open(argv[-1], "w") as handle:
                json.dump(self.manifest, handle)
        elif argv[1:2] == ["-c"]:
            return 0, "1.0\n"
        return 0, ""

    @property
    def inspector(self):
        return deploy_service_state.Inspector(self.query, proc=self.proc, wall=lambda: self.now)

    def did(self):
        """The calls that matter, in order, in short form."""
        names = []
        for argv in self.calls:
            if argv[0] == "systemctl":
                names.append(f"{argv[1]} {argv[2].removesuffix('.service')}")
            elif "install" in argv:
                names.append("pip install")
            elif "manifest" in argv:
                names.append("manifest")
        return names


UNITS = {
    "control": "tessera-control.service",
    "local-control": "tessera-local-control.service",
    "development-poll": "tessera-development-poll.service",
    "salad-safety": "tessera-salad-safety.service",
    "agents": "tessera-agents.service",
}


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy_upgrade, "package_version", lambda: "1.0")
    # The tests' own user stands in for root, which the agent host trusts.
    monkeypatch.setattr(deploy_upgrade_services, "MANIFEST_OWNER", os.getuid())
    tmp_path.chmod(0o755)
    return Host(tmp_path)


def plan_for(host, names=("control", "local-control"), **fields):
    _plan, path, _state = make_plan(host.root, behind=False, with_config=False, services=names)
    document = json.loads(path.read_text())
    document["repo_root"] = str(host.source)
    for service in document["services"]:
        unit = UNITS[service["name"]]
        service["stop_argv"] = ["systemctl", "stop", unit]
        service["restart_argv"] = ["systemctl", "start", unit]
    path.write_text(json.dumps(document | fields))
    return load_plan(path)


def upgrade(host, plan, execute=True):
    return deploy_upgrade.run_upgrade(
        plan,
        execute=execute,
        runner=host.runner,
        probe=Fakes().probe,
        sleep=lambda _s: None,
        inspector=host.inspector,
    )


def two_services(host, **venv):
    shared = host.venv(**venv)
    for name in ("control", "local-control"):
        host.unit(UNITS[name], shared)
    return shared


# -- the install comes first ------------------------------------------------------------------


def test_one_service_venv_is_installed_before_any_restart(host):
    venv = two_services(host)
    document = upgrade(host, plan_for(host, service_venv=str(venv)))
    assert document["result"] == "ok", document["steps"]
    assert host.did() == [
        "stop tessera-local-control",
        "stop tessera-control",
        "pip install",
        "start tessera-control",
        "start tessera-local-control",
    ]
    names = [name for name, _ok in steps(document)]
    assert names.index("health:local-control") < names.index("verify-services")
    assert names.index("verify-services") < names.index("smoke")
    [row] = document["service_venvs"]
    assert row["services"] == ["control", "local-control"] and row["ok"]
    rows = document["service_processes"]
    assert [(r["service"], r["status"], r["ok"]) for r in rows] == [
        ("control", "current", True),
        ("local-control", "current", True),
    ]
    assert all(r["started_at"] > r["installed_at"] for r in rows)


@pytest.mark.parametrize("late", [None, *UNITS])
def test_every_service_of_a_full_host_is_installed_first_and_checked(host, late):
    venv = host.venv()
    manifest = host.root / "agents" / "platform-agent-manifest.json"
    write(manifest, "{}")
    for name, unit in UNITS.items():
        agents = name == "agents"
        host.unit(unit, venv, **({"command": f"{AGENT_HOST} {manifest}"} if agents else {}))
    plan = plan_for(host, tuple(UNITS), service_venv=str(venv))

    def old_process(unit):
        # The last start: put one process back before the install.
        if late and unit == UNITS["agents"]:
            host.start(UNITS[late], host.now - 500)

    host.on_start = old_process
    document = upgrade(host, plan)
    did = host.did()
    starts = [i for i, step in enumerate(did) if step.startswith("start ")]
    assert len(starts) == len(UNITS)
    assert did.index("pip install") < did.index("manifest") < min(starts)
    status = {row["service"]: row["status"] for row in document["service_processes"]}
    assert status == {name: "stale" if name == late else "current" for name in UNITS}
    assert document["failed_step"] == ("verify-services" if late else None)


def test_a_plan_that_forgets_the_venv_is_refused_before_a_stop(host):
    venv = two_services(host)
    for execute in (False, True):
        document = upgrade(host, _reload(host) if execute else plan_for(host), execute)
        assert document["failed_step"] == "preflight"
        [first, second] = document["preflight"]["blocking"]
        assert first.startswith("service.control.venv (tessera-control.service runs from ")
        assert str(venv) in first and "service_venv" in first and "content_mismatch" in first
        assert second.startswith("service.local-control.venv")
    assert host.calls == []


def _reload(host):
    return load_plan(host.root / "plan" / "plan.json")


def test_a_release_installed_beforehand_needs_no_venv_in_the_plan(host):
    two_services(host, text="new")
    document = upgrade(host, plan_for(host))
    assert document["result"] == "ok", document["steps"]
    assert "pip install" not in host.did()


def test_the_opt_out_is_a_warning(host):
    two_services(host)
    document = upgrade(host, plan_for(host, allow_undeclared_venvs=True))
    assert document["result"] == "ok_with_warnings", document["steps"]
    assert any("allowed by allow_undeclared_venvs" in w for w in document["warnings"])
    [verified] = [s for s in document["steps"] if s["step"] == "verify-services"]
    assert verified["warnings"] and set(verified["warnings"]) <= set(document["warnings"])


def test_a_unit_that_does_not_exist_is_refused(host):
    venv = two_services(host)
    del host.units[UNITS["local-control"]]
    document = upgrade(host, plan_for(host, service_venv=str(venv)))
    assert document["preflight"]["blocking"] == [
        "service.local-control (tessera-local-control.service: not a loaded unit)"
    ]


# -- the check after the restart --------------------------------------------------------------


def test_code_installed_after_a_restart_fails_the_deploy_and_resumes(host):
    venv = two_services(host)
    plan = plan_for(host, service_venv=str(venv))

    def late(name):
        if name == UNITS["control"]:
            host.now += 20
            host.install(venv, "new")
            host.now += 1

    host.on_start = late
    document = upgrade(host, plan)
    assert document["result"] == "failed" and document["failed_step"] == "verify-services"
    detail = next(s["detail"] for s in document["steps"] if s["step"] == "verify-services")
    assert "control (tessera-control.service) started" in detail and "older code" in detail
    assert "local-control" not in detail
    assert [r["status"] for r in document["service_processes"]] == ["stale", "current"]
    assert "smoke" not in dict(steps(document))

    receipt = deploy_upgrade.write_receipt(plan, document)
    resume = {
        "runner": host.runner,
        "probe": Fakes().probe,
        "sleep": lambda _s: None,
        "inspector": host.inspector,
    }
    again = deploy_upgrade.resume_upgrade(plan, receipt, "verify-services", **resume)
    assert again["failed_step"] == "verify-services"  # nothing was restarted
    host.start(UNITS["control"], host.now)
    receipt = deploy_upgrade.write_receipt(plan, again)
    done = deploy_upgrade.resume_upgrade(plan, receipt, "verify-services", **resume)
    assert done["result"] == "ok", done["steps"]


def test_a_service_that_died_after_its_health_check_fails(host):
    venv = two_services(host)

    def die(name):
        if name == UNITS["local-control"]:
            host.units[UNITS["control"]]["pid"] = 0

    host.on_start = die
    document = upgrade(host, plan_for(host, service_venv=str(venv)))
    assert document["failed_step"] == "verify-services"
    assert document["service_processes"][0]["status"] == "not_running"


# -- services the plan leaves out -------------------------------------------------------------


def test_a_running_service_left_out_of_the_plan_is_refused(host):
    venv = two_services(host)
    host.unit(UNITS["agents"], venv, command=f"{AGENT_HOST} /m.json")
    document = upgrade(host, plan_for(host, service_venv=str(venv)))
    [blocking] = document["preflight"]["blocking"]
    assert blocking.startswith("units.tessera-agents.service (running, not in the plan")
    assert host.calls == []

    plan = json.loads((host.root / "plan" / "plan.json").read_text())
    plan |= {"units_not_restarted": [UNITS["agents"]], "allow_stale_units": True}
    (host.root / "plan" / "plan.json").write_text(json.dumps(plan))
    document = upgrade(host, _reload(host))
    assert document["result"] == "ok_with_warnings", document["steps"]
    [row] = [r for r in document["service_processes"] if r["service"] is None]
    assert (row["unit"], row["status"], row["ok"]) == (UNITS["agents"], "stale", False)
    assert any("tessera-agents.service started" in w for w in document["warnings"])


@pytest.mark.parametrize(
    "name,command",
    [
        ("tessera-salad-safety.service", "-m tessera_control.salad_safety_service --run"),
        ("tessera-exec-a.service", "-m tessera_control.campaign_salad_executor"),
    ],
)
def test_a_salad_unit_left_out_is_refused_unless_deferred_and_never_restarted(host, name, command):
    venv = two_services(host)
    host.unit(name, venv, command=command)
    document = upgrade(host, plan_for(host, service_venv=str(venv)))
    [blocking] = document["preflight"]["blocking"]
    assert blocking.startswith(f"units.{name} (running") and "a paid run" in blocking
    assert host.calls == []

    path = host.root / "plan" / "plan.json"
    deferred = {"units_not_restarted": [name], "allow_stale_units": True}
    path.write_text(json.dumps(json.loads(path.read_text()) | deferred))
    document = upgrade(host, _reload(host))
    assert document["result"] == "ok_with_warnings", document["steps"]
    assert not any(name in argv for argv in host.calls)
    assert any(name in w and "units_not_restarted" in w for w in document["warnings"])
    assert [r["status"] for r in document["service_processes"] if r["unit"] == name] == ["stale"]


def test_a_service_in_another_venv_matters_only_when_it_is_stale(host):
    venv = two_services(host)
    other = host.venv("other", age=5000)
    host.unit("tessera-watchdog.service", other, started=host.now - 100)
    assert upgrade(host, plan_for(host, service_venv=str(venv)), False)["result"] == "ok"
    host.start("tessera-watchdog.service", host.now - 9000)
    document = upgrade(host, _reload(host), False)
    [blocking] = document["preflight"]["blocking"]
    assert "tessera-watchdog.service" in blocking and "it runs older code" in blocking


def test_a_deploy_request_waits_on_the_same_refusal(host, monkeypatch):
    two_services(host)
    plan = plan_for(host)
    inspector = host.inspector
    monkeypatch.setattr(deploy_service_state, "Inspector", lambda: inspector)
    found = deploy_request.preflight_blockers(plan)
    blockers = {b.blocker_id for b in found}
    assert {"preflight:service.control.venv", "preflight:service.local-control.venv"} <= blockers
    # Summaries are stored and shown to agents: the check name only, never a host path.
    assert all(b.summary == f"deploy check {b.blocker_id.split(':', 1)[1]} fails" for b in found)
    assert not any("/" in b.summary for b in found)


# -- the agent host's manifest ----------------------------------------------------------------


def agent_host(host, **fields):
    venv = two_services(host)
    path = host.root / "agents" / "platform-agent-manifest.json"
    write(path, '{"tools": []}')
    host.unit(UNITS["agents"], venv, command=f"{AGENT_HOST} {path} --poll-seconds 15")
    names = ("control", "local-control", "agents")
    return path, plan_for(host, names, service_venv=str(venv), **fields)


def test_the_agent_manifest_is_regenerated_between_install_and_restart(host):
    path, plan = agent_host(host)
    planned = upgrade(host, plan, execute=False)["planned"]
    assert any("regenerate the agent host's manifest" in line for line in planned)
    document = upgrade(host, plan)
    assert document["result"] == "ok", document["steps"]
    did = host.did()
    assert did.index("pip install") < did.index("manifest") < did.index("start tessera-control")
    [argv] = [argv for argv in host.calls if "manifest" in argv]
    assert argv[1:4] == ["-I", "-m", "tessera_control.cli"] and "--agent-view" in argv
    assert json.loads(path.read_text()) == host.manifest
    assert path.stat().st_mode & 0o777 == 0o644
    row = document["agent_manifest"]
    assert row["ok"] and row["changed"] and row["tools"] == 1
    assert row["sha256"] != row["previous_sha256"]


def test_a_failed_manifest_leaves_the_old_file_and_resumes_at_the_install(host):
    path, plan = agent_host(host)
    host.manifest_exit = 2
    document = upgrade(host, plan)
    assert document["failed_step"] == "agent-manifest"
    assert document["agent_manifest"]["error_class"] == "generate_failed"
    assert path.read_text() == '{"tools": []}'
    assert not any(name.startswith("start") for name in host.did())
    assert deploy_upgrade._resume_point(plan, "agent-manifest") == "install-venvs"


def test_the_manifest_can_be_left_alone(host):
    path, plan = agent_host(host, agent_manifest=False)
    document = upgrade(host, plan)
    assert document["result"] == "ok" and document["agent_manifest"] is None
    assert path.read_text() == '{"tools": []}'


def test_an_unwritable_manifest_is_refused_before_a_stop(host):
    _path, plan = agent_host(host, agent_manifest=str(host.root / "absent" / "m.json"))
    document = upgrade(host, plan)
    [blocking] = document["preflight"]["blocking"]
    assert blocking.startswith("agent_manifest (its directory is not writable")
    assert host.calls == []


def test_a_manifest_the_host_would_refuse_is_made_trusted(host):
    path, plan = agent_host(host)
    path.write_text(json.dumps(host.manifest))
    path.chmod(0o666)
    path.parent.chmod(0o775)
    document = upgrade(host, plan)
    assert document["result"] == "ok", document["steps"]
    assert document["agent_manifest"]["changed"] is False  # the content; not the mode
    assert (path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777) == (0o644, 0o755)
    assert trust_problem(path, {os.getuid()}) is None


def test_a_deploy_that_cannot_leave_the_manifest_to_root_stops_nothing(host, monkeypatch):
    path, plan = agent_host(host)
    monkeypatch.setattr(deploy_upgrade_services, "MANIFEST_OWNER", os.getuid() + 1)
    monkeypatch.setattr(os, "geteuid", os.getuid if os.getuid() else lambda: 7)
    document = upgrade(host, plan)
    [blocking] = document["preflight"]["blocking"]
    assert "that root owns" in blocking and "agent_manifest to false" in blocking
    assert host.calls == [] and path.read_text() == '{"tools": []}'
    # Past the preflight (it can be long ago), the step itself checks and leaves the file.
    row = deploy_upgrade_services.refresh_agent_manifest(
        plan, str(path), host.inspector, host.runner
    )
    assert (row["ok"], row["error_class"]) == (False, "manifest_directory_owner_untrusted")
    assert path.read_text() == '{"tools": []}'


def test_root_gives_the_manifest_and_its_directory_to_root(host, monkeypatch):
    """As root the owner is set, whoever owned them before; the calls are recorded, not made."""
    path, plan = agent_host(host)
    given = []
    monkeypatch.setattr(deploy_upgrade_services, "MANIFEST_OWNER", 0)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda name, uid, gid: given.append((Path(name), uid)))
    row = deploy_upgrade_services.refresh_agent_manifest(
        plan, str(path), host.inspector, host.runner
    )
    owners = [name for name, uid in given if uid == 0]
    if os.getuid():
        assert owners[0] == path.parent
        # Nothing really changed owner here, and the check after the write says so.
        assert row["error_class"] == "manifest_directory_owner_untrusted"


def test_a_manifest_that_stays_untrusted_fails_its_step_before_the_start(host, monkeypatch):
    path, plan = agent_host(host)
    monkeypatch.setattr(deploy_upgrade_services, "_secure_directory", lambda directory: None)
    path.parent.chmod(0o777)
    document = upgrade(host, plan)
    assert document["failed_step"] == "agent-manifest"
    assert document["agent_manifest"]["error_class"] == "manifest_directory_writable_by_others"
    detail = next(s for s in document["steps"] if s["step"] == "agent-manifest")["detail"]
    assert "directory_writable_by_others" in detail and "must belong to root" in detail
    assert not any(name.startswith("start") for name in host.did())


def test_a_shared_directory_is_never_changed(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o1777)
    deploy_upgrade_services._secure_directory(shared)
    assert shared.stat().st_mode & 0o7777 == 0o1777


def test_an_agent_host_that_exits_after_its_start_fails_its_health_check(host):
    _path, plan = agent_host(host)
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        if host.units[UNITS["agents"]]["pid"] and "start tessera-agents" in host.did():
            host.units[UNITS["agents"]]["pid"] = 0  # it read its files and refused one

    document = deploy_upgrade.run_upgrade(
        plan,
        execute=True,
        runner=host.runner,
        probe=Fakes().probe,  # the control plane's address: healthy all along
        sleep=sleep,
        clock=itertools.count(0, 50).__next__,
        inspector=host.inspector,
    )
    assert document["failed_step"] in {"health:agents", "start"}, document["steps"]
    health = [r for r in document["services"] if r["step"] == "health"]
    assert [(r["name"], r["ok"]) for r in health] == [
        ("control", True), ("local-control", True), ("agents", False),
    ]  # fmt: skip
    assert "exited after its start" in health[-1]["detail"]


def test_a_host_without_agents_has_no_manifest_step(host):
    venv = two_services(host)
    document = upgrade(host, plan_for(host, service_venv=str(venv)))
    assert "manifest" not in host.did() and document["agent_manifest"] is None


# -- a resumed receipt is complete -------------------------------------------------------------


def failed_smoke(host, monkeypatch, **fields):
    """A deploy of a full host that failed at the smoke, with its receipt; the cause is fixed."""
    manifest, plan = agent_host(host, **fields)
    real = deploy_upgrade.preflight

    def failing(plan, *, smoke, startup=True):
        findings, blocking = real(plan, smoke=smoke, startup=startup)
        if any(name.startswith("start ") for name in host.did()):
            findings = [*findings, Finding("config.1.source_pin", "config", "fail", "stale pin")]
        return findings, blocking

    with monkeypatch.context() as patch:
        patch.setattr(deploy_upgrade, "preflight", failing)
        document = upgrade(host, plan)
    assert document["failed_step"] == "smoke", document["steps"]
    host.calls.clear()
    return manifest, plan, document, deploy_upgrade.write_receipt(plan, document)


def resume(host, plan, receipt, step="smoke", probe=None):
    return deploy_upgrade.resume_upgrade(
        plan,
        receipt,
        step,
        runner=host.runner,
        probe=probe or Fakes().probe,
        sleep=lambda _s: None,
        clock=itertools.count(0, 50).__next__,
        inspector=host.inspector,
    )


def down(name):
    def probe(health, **_):
        return (False, "down") if health.path.endswith("/" + name) else (True, "healthy")

    return probe


def rewrite(plan, document, **changes):
    """The receipt of the same run with other content (and a valid digest)."""
    return deploy_upgrade.write_receipt(plan, document | changes)


def test_a_deploy_resumed_at_the_smoke_has_a_complete_receipt_and_restarts_nothing(
    host, monkeypatch
):
    _manifest, plan, first, receipt = failed_smoke(host, monkeypatch)
    document = resume(host, plan, receipt)
    assert document["result"] == "ok", document["steps"]
    assert host.did() == []
    digest = json.loads(receipt.read_text())["receipt_sha256"]
    names = ["control", "local-control", "agents"]
    rows = document["services"]
    restarts = [r for r in rows if r["step"] == "restart"]
    assert [(r["name"], r["ok"], r["carried_from"]) for r in restarts] == [
        (name, True, digest) for name in names
    ]
    health = [r for r in rows if r["step"] == "health"]
    assert [(r["name"], r["ok"], "carried_from" in r) for r in health] == [
        (name, True, False) for name in names
    ]
    assert document["service_venvs"] == [first["service_venvs"][0] | {"carried_from": digest}]
    assert document["agent_manifest"] == first["agent_manifest"] | {"carried_from": digest}
    assert [r["status"] for r in document["service_processes"]] == ["current"] * 3


def test_a_resumed_receipt_keeps_the_earlier_warnings_and_fixes_once(host, monkeypatch):
    _manifest, plan, first, _receipt = failed_smoke(host, monkeypatch)
    lease = "1 execution lease(s) will lapse during the stop; allowed by --allow-lease-lapse"
    package = f"{plan.venvs[0]}: optional packages are installed without dependencies"
    unit = "agents (tessera-agents.service): its code is not checked"
    fix = {"fix": "config.drop_removed_keys", "receipt_sha256": "f" * 64}
    checked = [
        {**s, "warnings": [unit]} if s["step"] == "verify-services" else s for s in first["steps"]
    ]
    receipt = rewrite(
        plan,
        first,
        warnings=[lease, package, "health:local-control: down; a minor unit", unit],
        fixes=[fix],
        steps=checked,
    )
    digest = json.loads(receipt.read_text())["receipt_sha256"]
    document = resume(host, plan, receipt, probe=down("control"))
    assert document["failed_step"] == "recheck-health:control"
    # The health and process warnings are dropped: those checks run again and find nothing.
    assert document["warnings"] == [lease, package]
    receipt = deploy_upgrade.write_receipt(plan, document)
    done = resume(host, plan, receipt, "verify-services")
    assert done["result"] == "ok", done["steps"]
    assert done["warnings"] == [lease, package]
    assert done["fixes"] == [fix | {"carried_from": digest}]


def test_a_resume_that_installs_again_does_not_keep_the_old_install_warning(host):
    _manifest, plan = agent_host(host)
    host.manifest_exit = 2
    first = upgrade(host, plan)
    assert first["failed_step"] == "agent-manifest", first["steps"]
    host.manifest_exit = 0
    old = f"{plan.venvs[0]}: optional packages are installed without dependencies"
    receipt = rewrite(plan, first, warnings=["an earlier step", old])

    def probe(health, **options):
        return ("not_before" in options, "stopped until the resume starts it")

    document = resume(host, plan, receipt, "install-venvs", probe=probe)
    assert document["result"] == "ok", document["steps"]
    assert document["warnings"] == ["an earlier step"]


def test_a_service_down_at_a_late_resume_fails_it_and_the_next_resume_keeps_the_rows(
    host, monkeypatch
):
    _manifest, plan, first, receipt = failed_smoke(host, monkeypatch)
    document = resume(host, plan, receipt, probe=down("control"))
    assert document["result"] == "failed"
    assert document["failed_step"] == "recheck-health:control"
    receipt = deploy_upgrade.write_receipt(plan, document)
    # Its retry restarts nothing either, and a copied row keeps the receipt it came from.
    done = resume(host, plan, receipt, "verify-services")
    assert done["result"] == "ok", done["steps"]
    assert host.did() == []
    assert done["service_venvs"] == document["service_venvs"]
    assert done["agent_manifest"] == document["agent_manifest"]
    assert len([r for r in done["services"] if r["step"] == "restart"]) == 3


def test_a_manifest_or_venv_changed_since_blocks_the_resume_until_it_is_put_back(host, monkeypatch):
    manifest, plan, _first, receipt = failed_smoke(host, monkeypatch)
    made = manifest.read_text()
    manifest.write_text("{}")
    venv = host.root / "venv"
    installed = venv / "lib/python3.12/site-packages/tessera_control/__init__.py"
    release, when = installed.read_text(), installed.stat().st_mtime
    installed.write_text("RELEASE = 'other'\n")
    document = resume(host, plan, receipt)
    assert document["failed_step"] == "resume-check"
    [changed_venv, changed_manifest] = document["preflight"]["blocking"]
    assert "no longer holds the release: content_mismatch" in changed_venv
    assert changed_manifest.startswith("agent_manifest (it changed since")
    deploy_upgrade.write_receipt(plan, document)

    manifest.write_text(made)
    installed.write_text(release)
    os.utime(installed, (when, when))
    assert resume(host, plan, receipt)["result"] == "ok"  # the blocked one did not use it up


@pytest.mark.parametrize(
    "field,empty,blocker",
    [
        ("services", [], "service.control (the receipt records no restart"),
        ("service_venvs", [], "service_venv (the receipt records no install"),
        ("agent_manifest", None, "agent_manifest (the receipt does not record"),
    ],
)
def test_a_receipt_without_the_earlier_rows_is_not_resumed_to_ok(
    host, monkeypatch, field, empty, blocker
):
    _manifest, plan, first, _receipt = failed_smoke(host, monkeypatch)
    document = resume(host, plan, rewrite(plan, first, **{field: empty}))
    assert document["failed_step"] == "resume-check" and document["result"] == "failed"
    assert document["preflight"]["blocking"][0].startswith(blocker)
    assert host.did() == []


def test_a_resume_without_an_agent_manifest_step_has_none(host, monkeypatch):
    _manifest, plan, _first, receipt = failed_smoke(host, monkeypatch, agent_manifest=False)
    document = resume(host, plan, receipt)
    assert document["result"] == "ok" and document["agent_manifest"] is None


# -- reading units ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv,expected",
    [
        (["systemctl", "restart", "tessera-control"], (("systemctl",), "tessera-control.service")),
        (
            ["sudo", "-n", "/usr/bin/systemctl", "start", "a.service"],
            (("systemctl",), "a.service"),
        ),
        (["systemctl", "--user", "start", "a"], (("systemctl", "--user"), "a.service")),
        (["systemctl", "start", "a", "b"], None),
        (["systemctl", "start", "tessera.target"], None),
        (["systemctl", "-Mbox", "start", "a"], None),
        (["docker", "restart", "control"], None),
    ],
)
def test_the_unit_comes_from_the_restart_command(argv, expected):
    unit = deploy_service_state.unit_of(SimpleNamespace(restart_argv=argv))
    assert (None if unit is None else (unit.manager, unit.name)) == expected


def test_a_named_unit_covers_a_wrapper_script(host):
    venv = two_services(host)
    plan = plan_for(host, ("control",), service_venv=str(venv))
    service = plan.services[0].model_copy(
        update={"restart_argv": ["/usr/local/bin/restart"], "unit": UNITS["control"]}
    )
    assert deploy_service_state.unit_of(service).name == UNITS["control"]


def test_a_plan_without_systemd_queries_nothing(tmp_path):
    plan, _path, _state = make_plan(tmp_path, behind=False, with_config=False)

    def never(argv, timeout):
        pytest.fail("no unit may be queried")

    inspector = deploy_service_state.Inspector(never)
    document = deploy_upgrade.run_upgrade(
        plan,
        execute=True,
        runner=Fakes().runner,
        probe=Fakes().probe,
        sleep=lambda _s: None,
        inspector=inspector,
    )
    assert document["result"] == "ok" and document["service_processes"] == []


def test_a_real_process_start_is_read():
    if not os.path.exists("/proc/self/stat"):
        pytest.skip("no /proc")
    import subprocess
    import sys
    import time

    before = time.time()
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        started = deploy_service_state.Inspector().started(child.pid)
        assert before - 1 <= started <= time.time() + 1
    finally:
        child.communicate(b"\n")
    assert deploy_service_state.Inspector().started(child.pid) is None


def test_bytecode_written_by_a_running_service_does_not_age_it(host):
    venv = host.venv()
    before = identity.installed_at(str(venv))
    package = venv / "lib" / "python3.12" / "site-packages" / "tessera_control"
    write(package / "__pycache__" / "__init__.cpython-312.pyc", "x")
    assert identity.installed_at(str(venv)) == before == host.now - 5000

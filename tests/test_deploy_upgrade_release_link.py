"""deploy-upgrade: the release link is switched before any service is restarted."""

from __future__ import annotations

import json
import os

import pytest
from test_deploy_upgrade import make_plan
from test_deploy_upgrade_service_venvs import make_venv

from tessera_control import deploy_release_link, deploy_upgrade
from tessera_control.deploy_upgrade_plan import PlanError, load_plan

SERVICES = ("control", "web", "executor")
RESTARTS = ["restart-control", "restart-web", "restart-executor"]


class World:
    """Records commands and link switches in one list; a restart also notes the link it saw."""

    def __init__(self, link, monkeypatch):
        self.link = link
        self.events: list[str] = []
        self.seen: dict[str, str | None] = {}
        self.fail: set[str] = set()
        self.down: set[str] = set()
        self.running: set[str] = set(SERVICES)
        real = os.replace

        def replace(source, destination, **kwargs):
            real(source, destination, **kwargs)
            if str(destination) == str(link):
                self.events.append("switch")

        monkeypatch.setattr(deploy_release_link.os, "replace", replace)

    def runner(self, argv, timeout):
        command = argv[0]
        self.events.append(command)
        verb, _, name = command.partition("-")
        if command in self.fail:
            return 1, "boom"
        if verb == "stop":
            self.running.discard(name)
        elif verb == "restart":
            self.running.add(name)
            self.seen[name] = os.readlink(self.link) if self.link.is_symlink() else None
        return 0, "ok"

    def probe(self, health, **_):
        name = health.path.rsplit("/", 1)[-1]
        ok = name in self.running and name not in self.down
        return ok, "healthy" if ok else "down"


@pytest.fixture
def deploy(tmp_path, monkeypatch):
    return Deploy(tmp_path, monkeypatch)


class Deploy:
    def __init__(self, tmp_path, monkeypatch):
        releases = tmp_path / "releases"
        self.old, self.new = releases / "src-old", releases / "src-new"
        self.old.mkdir(parents=True)
        self.new.mkdir()
        self.link = releases / "current"
        self.link.symlink_to(self.old)
        _plan, self.path, _state = make_plan(
            tmp_path, behind=False, with_config=False, services=SERVICES
        )
        self.document = json.loads(self.path.read_text())
        self.document["release_link"] = {"link": str(self.link), "target": str(self.new)}
        self.document["services"][1]["serves_assets"] = True
        self.world = World(self.link, monkeypatch)
        self.monkeypatch = monkeypatch

    @property
    def plan(self):
        self.path.write_text(json.dumps(self.document))
        return load_plan(self.path)

    def _options(self):
        ticks = iter(range(0, 10**6, 5))
        return {
            "runner": self.world.runner,
            "probe": self.world.probe,
            "sleep": lambda _s: None,
            "clock": lambda: float(next(ticks)),
        }

    def run(self, execute=True, **extra):
        return deploy_upgrade.run_upgrade(self.plan, execute=execute, **self._options(), **extra)

    def resume(self, document, step):
        """Resume from the receipt of ``document``; only this resume's events are kept."""
        receipt = deploy_upgrade.write_receipt(self.plan, document)
        self.world.events.clear()
        self.world.seen.clear()
        return deploy_upgrade.resume_upgrade(self.plan, receipt, step, **self._options())

    def points_to(self):
        return os.readlink(self.link)

    def flip_back(self):
        self.link.unlink()
        self.link.symlink_to(self.old)


def names(document):
    return [s["step"] for s in document["steps"]]


def test_execute_switches_the_link_before_the_first_restart(deploy):
    document = deploy.run()
    assert document["result"] == "ok", document["steps"]
    assert deploy.world.events[-4:] == ["switch", *RESTARTS]
    assert set(deploy.world.seen.values()) == {str(deploy.new)}
    order = names(document)
    assert order.index("config-fixes") < order.index("switch-release")
    assert order.index("switch-release") < order.index("restart:control")
    assert document["release_link"] == {
        "link": str(deploy.link),
        "target": str(deploy.new),
        "previous_target": str(deploy.old),
        "changed": True,
        "ok": True,
    }
    assert sorted(p.name for p in deploy.link.parent.iterdir()) == ["current", "src-new", "src-old"]


def test_resume_at_the_asset_service_switches_before_restarting_it(deploy):
    deploy.world.fail = {"restart-web"}
    first = deploy.run()
    assert first["failed_step"] == "restart:web"
    deploy.world.fail = set()
    # The recorded run left the link on the old release, as when it was switched by hand.
    deploy.flip_back()
    document = deploy.resume(first, "restart:web")
    assert document["result"] == "ok", document["steps"]
    assert deploy.world.events == ["switch", "restart-web", "restart-executor"]
    assert deploy.world.seen["web"] == str(deploy.new)
    assert names(document)[:2] == ["resume-check", "switch-release"]


@pytest.mark.parametrize("step", ["config-fixes", "install-venvs"])
def test_resume_before_the_start_switches_before_every_restart(deploy, tmp_path, step):
    if step == "install-venvs":
        venv = str(make_venv(tmp_path, "venv"))
        deploy.document["service_venv"] = venv
        deploy.document["install_source"] = str(tmp_path / "src")
        ok = {"now": False}

        def install(services, source, runner, **_):
            deploy.world.events.append("install")
            return [
                deploy_upgrade.deploy_services.VenvResult(
                    venv, SERVICES, ok["now"], "1", None if ok["now"] else "x", 0
                )
            ]

        deploy.monkeypatch.setattr(deploy_upgrade.deploy_services, "install_service_venvs", install)
        first = deploy.run()
        ok["now"] = True
        before = ["install"]
    else:
        with deploy.monkeypatch.context() as patch:
            patch.setattr(
                deploy_upgrade, "_backup_configs", lambda *_: (_ for _ in ()).throw(OSError())
            )
            first = deploy.run()
        before = []
    assert first["failed_step"].startswith(step.removesuffix("s"))
    assert deploy.points_to() == str(deploy.old)  # not switched by a run that stopped earlier
    document = deploy.resume(first, step)
    assert document["result"] == "ok", document["steps"]
    assert deploy.world.events == [*before, "switch", *RESTARTS]
    assert deploy.world.seen["web"] == str(deploy.new)


def test_resume_at_a_health_step_switches_before_the_later_restarts(deploy):
    deploy.world.down = {"control"}
    first = deploy.run()
    assert first["failed_step"] == "health:control"
    deploy.world.down = set()
    deploy.flip_back()
    document = deploy.resume(first, "health:control")
    assert document["result"] == "ok", document["steps"]
    assert deploy.world.events == ["switch", "restart-web", "restart-executor"]


def test_resume_refuses_when_an_asset_service_started_before_the_switch(deploy):
    deploy.world.fail = {"restart-executor"}
    first = deploy.run()
    assert first["failed_step"] == "restart:executor"
    deploy.world.fail = set()
    deploy.flip_back()
    document = deploy.resume(first, "restart:executor")
    assert document["failed_step"] == "resume-check"
    assert "service.web (it serves assets" in document["steps"][0]["detail"]
    assert deploy.world.events == []


def test_resume_refuses_an_asset_service_whose_receipt_records_no_switch(deploy):
    """The link was switched by hand after the restart: it looks right, the service is stale."""
    wanted = deploy.document.pop("release_link")
    del deploy.document["services"][1]["serves_assets"]
    deploy.world.fail = {"restart-executor"}
    first = deploy.run()
    deploy.world.fail = set()
    deploy.document["release_link"] = wanted
    deploy.document["services"][1]["serves_assets"] = True
    deploy.link.unlink()
    deploy.link.symlink_to(deploy.new)
    document = deploy.resume(first, "restart:executor")
    assert document["failed_step"] == "resume-check"
    assert deploy.world.events == []


def test_a_resume_that_restarts_nothing_only_checks_the_link(deploy):
    del deploy.document["services"][1]["serves_assets"]
    real = deploy_upgrade.preflight
    with deploy.monkeypatch.context() as patch:
        calls = []

        def failing_smoke(plan, **kwargs):
            calls.append(1)
            findings, blocking = real(plan, **kwargs)
            if len(calls) > 1:
                findings.append(
                    deploy_upgrade.deploy_check.Finding("test.smoke", "state", "fail", "not ready")
                )
            return findings, blocking

        patch.setattr(deploy_upgrade, "preflight", failing_smoke)
        first = deploy.run()
    assert first["failed_step"] == "smoke"
    deploy.flip_back()
    document = deploy.resume(first, "smoke")
    assert document["failed_step"] == "switch-release"
    assert deploy.world.events == [] and deploy.points_to() == str(deploy.old)
    # Once the link is right again, the same step is taken up.
    deploy.link.unlink()
    deploy.link.symlink_to(deploy.new)
    document = deploy.resume(document, "smoke")
    assert document["result"] == "ok", document["steps"]
    assert document["release_link"]["changed"] is False and deploy.world.events == []


def broken_replace(*_a, **_k):
    raise PermissionError(13, "denied")


def test_a_failed_switch_restarts_nothing_and_can_be_resumed(deploy):
    with deploy.monkeypatch.context() as patch:
        patch.setattr(deploy_release_link.os, "symlink", broken_replace)
        first = deploy.run()
    assert first["result"] == "failed" and first["failed_step"] == "switch-release"
    assert not any(e.startswith("restart") for e in deploy.world.events)
    assert first["release_link"]["ok"] is False and first["release_link"]["changed"] is False
    assert deploy.points_to() == str(deploy.old)
    document = deploy.resume(first, "switch-release")
    assert document["result"] == "ok", document["steps"]
    assert deploy.world.events == ["switch", *RESTARTS]


def test_a_switch_that_fails_in_a_resume_is_resumed_at_the_same_step(deploy):
    deploy.world.fail = {"restart-web"}
    first = deploy.run()
    deploy.world.fail = set()
    deploy.flip_back()
    with deploy.monkeypatch.context() as patch:
        patch.setattr(deploy_release_link.os, "symlink", broken_replace)
        second = deploy.resume(first, "restart:web")
    assert second["failed_step"] == "switch-release" and deploy.world.events == []
    document = deploy.resume(second, "restart:web")
    assert document["result"] == "ok", document["steps"]
    assert deploy.world.events == ["switch", "restart-web", "restart-executor"]


def test_a_link_already_at_the_target_is_recorded_and_left_alone(deploy):
    deploy.link.unlink()
    deploy.link.symlink_to("src-new")  # a relative link to the same directory
    document = deploy.run()
    assert document["result"] == "ok", document["steps"]
    assert "switch" not in deploy.world.events and deploy.points_to() == "src-new"
    assert document["release_link"]["changed"] is False
    assert document["release_link"]["previous_target"] == "src-new"


def test_an_absent_link_is_created(deploy):
    deploy.link.unlink()
    document = deploy.run()
    assert document["result"] == "ok", document["steps"]
    assert document["release_link"]["previous_target"] is None
    assert deploy.points_to() == str(deploy.new)


def test_a_failure_before_the_migrate_restores_services_on_the_old_release(deploy):
    def broken(*_a, **_k):
        raise ValueError("no")

    document = deploy.run(backup=broken)
    assert document["failed_step"] == "backup" and names(document)[-1] == "restore-services"
    assert "switch" not in deploy.world.events
    assert set(deploy.world.seen.values()) == {str(deploy.old)}


def test_a_dry_run_reports_the_switch_and_changes_nothing(deploy):
    document = deploy.run(execute=False)
    [planned] = [p for p in document["planned"] if "release link" in p]
    assert str(deploy.old) in planned and str(deploy.new) in planned
    assert deploy.points_to() == str(deploy.old) and deploy.world.events == []


def test_a_plan_without_a_release_link_is_unchanged(deploy):
    del deploy.document["release_link"]
    del deploy.document["services"][1]["serves_assets"]
    plan = deploy.plan
    assert "switch-release" not in deploy_upgrade.plan_steps(plan)
    document = deploy.run()
    assert document["result"] == "ok"
    assert "release_link" not in document and "switch-release" not in names(document)
    assert deploy.points_to() == str(deploy.old)


@pytest.mark.parametrize("wrong", ["file", "directory", "no-target", "target-file", "no-parent"])
def test_an_unusable_link_blocks_before_anything_is_stopped(deploy, wrong):
    if wrong in {"file", "directory"}:
        deploy.link.unlink()
        deploy.link.write_text("x") if wrong == "file" else deploy.link.mkdir()
    elif wrong == "no-parent":
        deploy.document["release_link"]["link"] = str(deploy.link.parent / "missing" / "current")
    else:
        deploy.new.rmdir()
        if wrong == "target-file":
            deploy.new.write_text("x")
    document = deploy.run()
    assert document["failed_step"] == "preflight" and deploy.world.events == []
    assert "plan.release_link" in document["steps"][0]["detail"]


@pytest.mark.parametrize(
    "change",
    [
        {"link": "releases/current"},
        {"target": "src-new"},
        {"extra": "x"},
        {"target": None},
        "below",
        "no-link",
    ],
)
def test_the_plan_refuses_a_malformed_release_link(deploy, change):
    if change == "no-link":
        del deploy.document["release_link"]  # a service still says serves_assets
    elif change == "below":
        deploy.document["release_link"]["target"] = str(deploy.link / "src")
    else:
        deploy.document["release_link"].update(change)
    with pytest.raises(PlanError):
        _ = deploy.plan

"""``deploy-upgrade`` pins the executor config to the source its own install put in place, never to
the source that was there before, and a resume never reaches the smoke with a stale pin."""

from __future__ import annotations

import hashlib
import json
import shutil

import pytest
from test_deploy_config import executor_document
from test_deploy_config import write as write_config
from test_deploy_state import PROFILES_SCHEMA, salad_profile
from test_deploy_upgrade_running_code import UNITS, Host, plan_for, rewrite, two_services, upgrade
from test_deploy_upgrade_running_code import resume as resume_at

from tessera_control import deploy_config, deploy_upgrade, deploy_venv_identity
from tessera_control import salad_live_check as live
from tessera_control.campaign_salad_executor import load_config

COMMIT = "a" * 40  # the plan's source_revision
OLD_COMMIT = "b" * 40
STEP = "refresh-source-pin"
CONTROL, LOCAL = UNITS["control"], UNITS["local-control"]


class PinHost(Host):
    """A host whose deploy command runs from the service virtualenv that the plan reinstalls, or
    from the source tree ``running`` when a test sets another one."""

    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path)
        self.venv_root = two_services(self)
        self.site = self.venv_root / "lib" / "python3.12" / "site-packages"
        self.running = self.site
        measure = live.source_digest
        monkeypatch.setattr(
            live, "source_digest", lambda root=None: measure(self.running if root is None else root)
        )
        base = tmp_path / "executor"
        base.mkdir(mode=0o700)
        self.old_pin = live.installed_source_pin(OLD_COMMIT)
        document = dict(executor_document(base), source_revision=self.old_pin)
        profiles = {"schema": PROFILES_SCHEMA, "profiles": [salad_profile("gpu-main")]}
        (base / "profiles").write_text(json.dumps(profiles))
        self.config = write_config(base, document)
        self.original = self.config.read_bytes()
        self.pins_at_start = []
        self.on_start = lambda _name: self.pins_at_start.append(self.pin)

    def plan(self, **fields):
        fields = {"service_venv": str(self.venv_root)} | fields
        return plan_for(self, executor_configs=[str(self.config)], **fields)

    @property
    def pin(self):
        return json.loads(self.config.read_text())["source_revision"]

    @property
    def installed(self):
        """The pin the executor accepts: of the source in its virtualenv."""
        return live.installed_source_pin(COMMIT, self.site)

    def set_pin(self, pin):
        document = json.loads(self.config.read_text())
        self.config.write_text(json.dumps(document | {"source_revision": pin}))


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy_upgrade, "package_version", lambda: "1.0")
    tmp_path.chmod(0o755)
    return PinHost(tmp_path, monkeypatch)


def names(document):
    return [step["step"] for step in document["steps"]]


def pin_fixes(document):
    return [row for row in document["fixes"] if row["fix"] == "refresh_source_pin"]


def stopped_until_started(health, **options):
    return ("not_before" in options, "stopped until the resume starts it")


def failed_at_smoke(host, monkeypatch, plan):
    """A finished install and start whose smoke failed, with its receipt."""
    real = deploy_upgrade.preflight

    def failing(plan, *, smoke, startup=True):
        findings, blocking = real(plan, smoke=smoke, startup=startup)
        if host.pins_at_start:
            bad = deploy_upgrade.deploy_check.Finding("test.smoke", "state", "fail", "not ready")
            findings = [*findings, bad]
        return findings, blocking

    with monkeypatch.context() as patch:
        patch.setattr(deploy_upgrade, "preflight", failing)
        document = upgrade(host, plan)
    assert document["failed_step"] == "smoke", document["steps"]
    host.calls.clear()
    return document


def test_the_pin_records_the_source_the_deploy_installed(host):
    plan = host.plan()
    document = upgrade(host, plan)
    assert document["result"] == "ok", document["steps"]
    assert host.installed.split("+")[1] != host.old_pin.split("+")[1]  # the install changed it
    assert host.pin == host.installed
    assert load_config(host.config).source_revision == host.installed
    assert host.pins_at_start == [host.installed] * 2  # before the first restart
    order = names(document)
    assert order.index(f"install-venv:{host.venv_root}") < order.index(STEP)
    assert order.index(STEP) < order.index("restart:control")
    [fix] = pin_fixes(document)
    receipts = (host.root / "receipts").glob("deploy-fix-*")
    written = {row["receipt_sha256"]: row for row in (json.loads(p.read_text()) for p in receipts)}
    assert written[fix["receipt_sha256"]]["source_revision"] == host.installed
    assert "warnings" not in document


def test_the_original_config_is_copied_before_the_pin_changes(host):
    document = upgrade(host, host.plan())
    [row] = document["backup"]["config_backups"]
    copies = host.root / "backups" / (document["backup"]["name"] + "-configs")
    assert (copies / "config-0.json").read_bytes() == host.original
    assert row["sha256"] == hashlib.sha256(host.original).hexdigest()


def test_the_pin_is_refreshed_after_the_release_link_is_switched(host):
    target = host.root / "releases" / "new"
    target.mkdir(parents=True)
    link = {"link": str(target.parent / "current"), "target": str(target)}
    plan = host.plan(release_link=link)
    order = names(upgrade(host, plan))
    assert order.index("switch-release") < order.index(STEP) < order.index("restart:control")
    steps = deploy_upgrade.resumable_steps(plan)
    assert steps[:5] == ["config-fixes", "install-venvs", "switch-release", STEP, "restart:control"]


def test_the_dry_run_names_the_refresh_after_the_install_even_when_the_pin_is_right_now(host):
    document = upgrade(host, host.plan(), execute=False)
    planned = document["planned"]
    [pin] = [i for i, line in enumerate(planned) if "pin executor source_revision" in line]
    [install] = [i for i, line in enumerate(planned) if "reinstall the release" in line]
    [start] = [i for i, line in enumerate(planned) if line.startswith("start in order")]
    assert install < pin < start and "measured after the install" in planned[pin]
    assert host.config.read_bytes() == host.original


def test_a_pin_that_cannot_be_refreshed_stops_before_any_restart_and_resumes(host, monkeypatch):
    plan = host.plan()
    with monkeypatch.context() as patch:

        def unwritable(*_args, **_kwargs):
            raise OSError("disk")

        patch.setattr(deploy_config, "write_private_json", unwritable)
        first = upgrade(host, plan)
    assert first["result"] == "failed" and first["failed_step"] == STEP
    assert "services left stopped, backup backup-" in first["steps"][-1]["detail"]
    assert host.pins_at_start == [] and host.pin == host.old_pin and pin_fixes(first) == []
    assert (host.root / "backups" / first["backup"]["name"]).is_dir()
    receipt = deploy_upgrade.write_receipt(plan, first)
    document = resume_at(host, plan, receipt, STEP, probe=stopped_until_started)
    assert document["result"] == "ok", document["steps"]
    assert host.pins_at_start == [host.installed] * 2
    assert document["backup"]["config_backups"] == first["backup"]["config_backups"]


def test_a_source_that_cannot_be_measured_after_the_install_stops_before_any_restart(host):
    runner = host.runner

    def install_with_a_link(argv, timeout):
        done = runner(argv, timeout)
        if "pip" in argv and "install" in argv:
            package = host.site / "tessera_worker"
            package.mkdir(exist_ok=True)
            (package / "link.py").symlink_to(host.site / "tessera_control" / "__init__.py")
        return done

    host.runner = install_with_a_link
    # The files are compared with the release first; only the measurement is under test here.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            deploy_upgrade.deploy_services.deploy_venv_identity,
            "content_check",
            lambda *_a, **_k: (None, None),
        )
        document = upgrade(host, host.plan())
    assert document["failed_step"] == STEP, document["steps"]
    assert host.pins_at_start == [] and host.pin == host.old_pin


@pytest.mark.parametrize("damage", ["removed", "changed"])
def test_without_the_copy_of_the_original_the_pin_is_not_changed(host, monkeypatch, damage):
    plan = host.plan()
    first = failed_at_smoke(host, monkeypatch, plan)
    host.set_pin(host.old_pin)
    copy = host.root / "backups" / (first["backup"]["name"] + "-configs") / "config-0.json"
    copy.unlink() if damage == "removed" else copy.write_text("{}")
    document = resume_at(host, plan, deploy_upgrade.write_receipt(plan, first))
    assert document["failed_step"] == STEP
    assert "config_copies_missing" in document["steps"][-1]["detail"]
    assert "no further service was restarted" in document["steps"][-1]["detail"]
    assert host.pin == host.old_pin


@pytest.mark.parametrize("fixed_by_hand", [False, True])
def test_a_resume_at_the_smoke_pins_a_run_that_pinned_before_its_install(
    host, monkeypatch, fixed_by_hand
):
    """The receipt of an older release: pinned in config-fixes, no refresh step, smoke failed."""
    plan = host.plan()
    first = failed_at_smoke(host, monkeypatch, plan)
    early = {"fix": "refresh_source_pin", "receipt_sha256": "e" * 64}
    kept = [step for step in first["steps"] if step["step"] != STEP]
    receipt = rewrite(plan, first, fixes=[early], steps=kept)
    stale = f"{COMMIT}+{host.old_pin.split('+')[1]}"  # the new commit with the old digest
    host.set_pin(host.installed if fixed_by_hand else stale)
    document = resume_at(host, plan, receipt)
    assert document["result"] == "ok", document["steps"]
    assert host.pin == host.installed and host.did() == []
    order = names(document)
    assert order.index(STEP) < order.index("recheck-health:control") < order.index("smoke")
    carried, *new = pin_fixes(document)
    assert carried["carried_from"] == json.loads(receipt.read_text())["receipt_sha256"]
    assert len(new) == (0 if fixed_by_hand else 1)
    # Nothing was restarted, so a running executor may hold the pin it read at its start.
    warned = [w for w in document.get("warnings", []) if "restart the executor" in w]
    assert len(warned) == (0 if fixed_by_hand else 1)


@pytest.mark.parametrize("step", ["install-venvs", "restart:local-control", "verify-services"])
def test_a_resume_at_every_other_step_pins_before_it_goes_on(host, monkeypatch, step):
    plan = host.plan()
    runner = host.runner

    def failing(argv, timeout):
        if step == "install-venvs" and "pip" in argv or argv[1:] == ["start", LOCAL]:
            return 1, "boom"
        return runner(argv, timeout)

    if step == "verify-services":
        with monkeypatch.context() as patch:
            patch.setattr(
                deploy_upgrade.deploy_upgrade_services, "verify", lambda *_a, **_k: ([], ["x"], [])
            )
            first = upgrade(host, plan)
    else:
        host.runner = failing
        first = upgrade(host, plan)
        host.runner = runner
    expected = f"install-venv:{host.venv_root}" if step == "install-venvs" else step
    assert first["failed_step"] == expected, first["steps"]
    host.set_pin(host.old_pin)
    host.pins_at_start.clear()

    def probe(health, **options):
        up = step == "verify-services" or "not_before" in options
        return up, "healthy" if up else "stopped"

    receipt = deploy_upgrade.write_receipt(plan, first)
    document = resume_at(host, plan, receipt, step, probe=probe)
    assert document["result"] == "ok", document["steps"]
    assert host.pin == host.installed
    assert set(host.pins_at_start) <= {host.installed}


def test_a_late_resume_that_fails_to_pin_is_taken_up_at_its_own_step(host):
    plan = host.plan()
    assert deploy_upgrade._resume_point(plan, STEP) == STEP
    assert deploy_upgrade._resume_point(plan, STEP, "install-venvs") == STEP
    for late in ("restart:local-control", "health:control", "verify-services", "smoke"):
        assert deploy_upgrade._resume_point(plan, STEP, late) == late


def test_a_plan_without_a_commit_or_an_executor_config_has_no_refresh_step(host):
    plan = host.plan()
    no_commit = plan.model_copy(update={"source_revision": None})
    host.set_pin(f"{COMMIT}+sha256:{'0' * 64}")
    document = upgrade(host, no_commit)
    assert document["failed_step"] == "preflight"
    assert document["preflight"]["blocking"] == ["config.1.source_pin"]
    for other in (no_commit, plan.model_copy(update={"executor_configs": []})):
        assert STEP not in deploy_upgrade.plan_steps(other)


# -- the pin is of the source the executor runs, and the smoke measures the same -----------------


def failed_pin(document):
    """The detail of a run that stopped at the pin and left no pin behind."""
    assert document["failed_step"] == STEP, document["steps"]
    assert names(document)[-1] == STEP and pin_fixes(document) == []
    detail = document["steps"][-1]["detail"]
    assert "no pin was changed" in detail and "backup backup-" in detail
    return detail


@pytest.fixture
def unchecked_content(monkeypatch):
    """The resume also compares the venvs with the release; only the pin step is under test."""
    monkeypatch.setattr(deploy_venv_identity, "content_check", lambda *_a, **_k: (None, None))


def make_editable(host, root):
    """Replace the installed package by a ``.pth`` line that names ``root``."""
    shutil.rmtree(host.site / "tessera_control")
    (host.site / "__editable__.tessera_control-1.0.pth").write_text(f"{root}\n")


def test_a_command_run_from_a_clean_checkout_of_the_release_pins_the_service_venv(host):
    host.running = host.source / "src"
    document = upgrade(host, host.plan())
    assert document["result"] == "ok", document["steps"]
    assert host.pin == host.installed and host.pins_at_start == [host.installed] * 2


@pytest.mark.parametrize("difference", ["extra", "changed"])
def test_a_command_run_from_other_source_than_the_venv_fails_before_any_restart(host, difference):
    """The smoke measures the command's own tree, so it would accept a pin the executor refuses."""
    host.running = host.root / "other" / "src"
    shutil.copytree(host.source / "src", host.running)
    name = "stray.py" if difference == "extra" else "__init__.py"
    (host.running / "tessera_control" / name).write_text("LOCAL = 1\n")
    plan = host.plan()
    first = upgrade(host, plan)
    detail = failed_pin(first)
    assert "command_source_differs" in detail and "services left stopped, " in detail
    assert host.pin == host.old_pin and host.pins_at_start == []
    assert (host.root / "backups" / first["backup"]["name"]).is_dir()
    # The same step goes on once the command runs from the release.
    host.running = host.source / "src"
    receipt = deploy_upgrade.write_receipt(plan, first)
    document = resume_at(host, plan, receipt, STEP, probe=stopped_until_started)
    assert document["result"] == "ok", document["steps"]
    assert host.pins_at_start == [host.installed] * 2


def test_a_resume_at_the_smoke_from_other_source_never_reaches_the_smoke(host, monkeypatch):
    plan = host.plan()
    first = failed_at_smoke(host, monkeypatch, plan)
    host.running = host.root / "other" / "src"
    shutil.copytree(host.source / "src", host.running)
    (host.running / "tessera_control" / "stray.py").write_text("LOCAL = 1\n")
    # A pin of the command's own tree: the smoke alone would call it right.
    host.set_pin(wrong := live.installed_source_pin(COMMIT))
    document = resume_at(host, plan, deploy_upgrade.write_receipt(plan, first))
    assert document["failed_step"] == STEP, document["steps"]
    assert "command_source_differs" in document["steps"][-1]["detail"]
    assert "no further service was restarted" in document["steps"][-1]["detail"]
    assert "smoke" not in names(document) and host.did() == [] and host.pin == wrong


def test_service_venvs_that_hold_different_source_are_not_pinned(
    host, monkeypatch, unchecked_content
):
    second = host.venv("second")
    host.units[LOCAL]["venv"] = second
    plan = host.plan()
    services = [
        s.model_copy(update={"venv": str(second)}) if s.name == "local-control" else s
        for s in plan.services
    ]
    plan = plan.model_copy(update={"services": services})
    first = failed_at_smoke(host, monkeypatch, plan)
    assert host.pin == host.installed
    site = second / "lib" / "python3.12" / "site-packages"
    (site / "tessera_control" / "stray.py").write_text("LOCAL = 1\n")
    host.set_pin(host.old_pin)
    document = resume_at(host, plan, deploy_upgrade.write_receipt(plan, first))
    assert document["failed_step"] == STEP, document["steps"]
    assert "venvs_differ" in document["steps"][-1]["detail"]
    assert host.pin == host.old_pin and host.did() == []


def test_a_venv_without_the_package_is_not_pinned_from_the_command(
    host, monkeypatch, unchecked_content
):
    plan = host.plan()
    first = failed_at_smoke(host, monkeypatch, plan)
    host.running = host.source / "src"
    shutil.rmtree(host.site / "tessera_control")
    host.set_pin(host.old_pin)
    document = resume_at(host, plan, deploy_upgrade.write_receipt(plan, first))
    assert document["failed_step"] == STEP, document["steps"]
    assert "source_unmeasurable" in document["steps"][-1]["detail"]
    assert host.pin == host.old_pin


@pytest.mark.parametrize("same", [True, False])
def test_an_editable_venv_is_measured_in_the_checkout_it_imports(host, same):
    checkout = host.root / "editable" / "src"
    shutil.copytree(host.source / "src", checkout)
    if not same:
        (checkout / "tessera_control" / "stray.py").write_text("LOCAL = 1\n")
    make_editable(host, checkout)
    host.running = host.source / "src"
    assert deploy_venv_identity.core_root(str(host.venv_root)) == checkout
    root, problem = deploy_upgrade._source_to_pin(host.plan())
    if same:
        assert (root, problem) == (checkout, None)
    else:
        assert root is None and "command_source_differs" in problem


def test_an_editable_venv_whose_checkout_is_gone_cannot_be_measured(host):
    make_editable(host, host.root / "gone")
    assert deploy_venv_identity.core_root(str(host.venv_root)) is None
    assert "source_unmeasurable" in deploy_upgrade._source_to_pin(host.plan())[1]


def test_a_plan_that_installs_no_venv_pins_the_source_of_the_command(host):
    host.install(host.venv_root, "new")  # by hand, before the deploy
    host.running = host.source / "src"
    plan = host.plan(service_venv=None)
    assert deploy_upgrade._source_to_pin(plan) == (None, None)
    document = upgrade(host, plan)
    assert document["result"] == "ok", document["steps"]
    assert document["service_venvs"] == [] and "pip install" not in host.did()
    assert host.pin == live.installed_source_pin(COMMIT)
    assert host.pins_at_start == [host.pin] * 2


def test_a_failure_names_the_services_that_were_never_stopped(host):
    plan = host.plan()
    assert deploy_upgrade._left_stopped(plan) == "services left stopped"
    control, local = plan.services
    control = control.model_copy(update={"stop_argv": None})
    some = plan.model_copy(update={"services": [control, local]})
    assert deploy_upgrade._left_stopped(some) == (
        "services left stopped except control (no stop_argv)"
    )
    none = plan.model_copy(update={"services": [control]})
    assert deploy_upgrade._left_stopped(none) == "no service was stopped or restarted"

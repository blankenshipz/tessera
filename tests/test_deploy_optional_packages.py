"""A deploy reinstalls the optional workspace packages a service venv has, and adds no other."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_deploy_upgrade import Fakes, make_plan
from test_deploy_venv_identity import VERSION, building_venv, make_wheel, offline_runner

from tessera_control import deploy_services, deploy_upgrade
from tessera_control import deploy_venv_identity as identity
from tessera_control.deploy_upgrade_plan import PlanError, load_plan


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def add_package(checkout, name, text, version="0.1.0", requires=()):
    module = name.replace("-", "_")
    root = checkout / "packages" / name
    write(
        root / "pyproject.toml",
        '[build-system]\nrequires = ["setuptools>=77,<82"]\n'
        'build-backend = "setuptools.build_meta"\n'
        f'[project]\nname = "{name}"\nversion = "{version}"\n'
        f"dependencies = {json.dumps(list(requires))}\n"
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n',
    )
    write(root / "src" / module / "__init__.py", text)


def installed(site, name, text, *, editable=False):
    module = name.replace("-", "_")
    info = site / f"{module}-0.1.0.dist-info"
    write(info / "METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: 0.1.0\n")
    record = f"{module}/__init__.py,,\n{module}/removed.py,,\n{info.name}/METADATA,,\n"
    write(info / "RECORD", record)
    write(info / "INSTALLER", "pip\n")
    if editable:
        write(
            info / "direct_url.json",
            json.dumps({"url": "file:///elsewhere", "dir_info": {"editable": True}}),
        )
    else:
        write(site / module / "__init__.py", text)


# -- with a real venv and real pip ------------------------------------------------------------


def test_only_the_installed_packages_and_the_named_one_are_installed(tmp_path):
    checkout = tmp_path / "checkout"
    core = {"tessera_control/__init__.py": "CORE = 1\n"}
    wheel = make_wheel(tmp_path / "dist", core)
    write(checkout / "src" / "tessera_control" / "__init__.py", "CORE = 1\n")
    add_package(checkout, "tessera-alpha", "A = 'new'\n", requires=["not-here>=1"])
    add_package(checkout, "tessera-beta", "B = 'new'\n")
    add_package(checkout, "tessera-gamma", "C = 'new'\n")
    add_package(checkout, "tessera-delta", "D = 'new'\n")
    site = building_venv(tmp_path / "venv")
    installed(site, "tessera-alpha", "A = 'old'\n")
    write(site / "tessera_alpha" / "removed.py", "")  # a module the release no longer has
    installed(site, "tessera-beta", "", editable=True)
    installed(site, "tessera-elsewhere", "E = 1\n")

    calls = []
    [result] = deploy_services.install_service_venvs(
        [SimpleNamespace(name="control", venv=str(tmp_path / "venv"))],
        str(wheel),
        offline_runner(calls),
        timeout=300,
        expected_version=VERSION,
        packages_root=str(checkout),
        extra_packages=["tessera-gamma"],
    )
    assert result.ok, (result, calls)
    rows = [(r["name"], r["action"], r["was_editable"], r["ok"]) for r in result.packages]
    assert rows == [
        ("tessera-alpha", "reinstalled", False, True),
        ("tessera-beta", "reinstalled", True, True),
        ("tessera-elsewhere", "not_in_release", False, True),
        ("tessera-gamma", "installed", False, True),
    ]
    assert (site / "tessera_alpha" / "__init__.py").read_text() == "A = 'new'\n"
    assert (site / "tessera_beta" / "__init__.py").read_text() == "B = 'new'\n"
    assert (site / "tessera_gamma").is_dir() and not (site / "tessera_delta").exists()
    assert (site / "tessera_elsewhere" / "__init__.py").read_text() == "E = 1\n"
    assert not (checkout / "packages" / "tessera-alpha" / "build").exists()
    [pip] = [argv for argv in calls if "--force-reinstall" in argv]
    assert "--no-deps" in pip
    assert [p.rsplit("/", 1)[-1] for p in pip if "/packages/" in p] == [
        "tessera-alpha",
        "tessera-beta",
        "tessera-gamma",
    ]
    # Nothing resolves dependencies, so what is missing is said.
    assert any("not-here" in line for line in result.unmet)
    assert not (site / "tessera_alpha" / "removed.py").exists()
    venv = str(tmp_path / "venv")
    assert identity.stale_packages(venv, str(checkout)) == []
    write(site / "tessera_beta" / "__init__.py", "B = 'edited'\n")
    assert identity.stale_packages(venv, str(checkout)) == ["tessera-beta"]


# -- through a plan, with a pip that only copies ----------------------------------------------


class Pip(Fakes):
    """Installs by copying; ``skip`` names packages it reports as installed but leaves alone."""

    def __init__(self, site, *, skip=()):
        super().__init__()
        self.site, self.skip = site, skip

    def runner(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[1:2] == ["-c"]:
            return 0, "1.0\n"
        for path in argv if "install" in argv else ():
            source = Path(path) / "src"
            for package in source.glob("tessera_*") if path.startswith("/") else ():
                if package.name not in self.skip:
                    shutil.rmtree(self.site / package.name, ignore_errors=True)
                    shutil.copytree(package, self.site / package.name)
        return 0, ""


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy_upgrade, "package_version", lambda: "1.0")
    checkout, venv = tmp_path / "checkout", tmp_path / "venv"
    write(checkout / "src" / "tessera_control" / "__init__.py", "CORE = 1\n")
    add_package(checkout, "tessera-alpha", "A = 'new'\n")
    add_package(checkout, "tessera-beta", "B = 'new'\n")
    write(venv / "pyvenv.cfg", "version = 3.12\n")
    write(venv / "bin" / "python", "#!/bin/sh\n")
    (venv / "bin" / "python").chmod(0o755)
    site = venv / "lib" / "python3.12" / "site-packages"
    installed(site, "tessera-alpha", "A = 'old'\n")
    _plan, path, _state = make_plan(tmp_path, behind=False, with_config=False)

    def plan(**fields):
        document = json.loads(path.read_text())
        document |= {"service_venv": str(venv), "install_source": str(checkout)} | fields
        path.write_text(json.dumps(document))
        return load_plan(path)

    return SimpleNamespace(site=site, plan=plan)


def upgrade(plan, pip, execute=True):
    return deploy_upgrade.run_upgrade(
        plan, execute=execute, runner=pip.runner, probe=pip.probe, sleep=lambda _s: None
    )


def test_the_receipt_records_each_optional_package(world):
    pip = Pip(world.site)
    document = upgrade(world.plan(), pip)
    assert document["result"] == "ok", document["steps"]
    [venv] = document["service_venvs"]
    assert venv["optional_packages"] == [
        {
            "name": "tessera-alpha",
            "version": "0.1.0",
            "action": "reinstalled",
            "was_editable": False,
            "ok": True,
            "error_class": None,
        }
    ]
    assert (world.site / "tessera_alpha" / "__init__.py").read_text() == "A = 'new'\n"
    assert not (world.site / "tessera_beta").exists()
    restart = pip.calls.index(["restart-control"])
    assert max(i for i, argv in enumerate(pip.calls) if "install" in argv) < restart


def test_a_package_that_stays_old_stops_the_deploy_before_the_restart(world):
    pip = Pip(world.site, skip=("tessera_alpha",))
    document = upgrade(world.plan(), pip)
    assert document["failed_step"].startswith("install-venv:")
    [venv] = document["service_venvs"]
    assert venv["error_class"] == "content_mismatch" and not venv["optional_packages"][0]["ok"]
    assert "in optional package(s) tessera-alpha" in document["steps"][-2]["detail"]
    assert ["restart-control"] not in pip.calls


def test_a_plan_may_add_a_package_the_release_has(world):
    plan = world.plan(install_optional_packages=["tessera-beta"])
    assert any("tessera-beta" in line for line in upgrade(plan, Pip(world.site), False)["planned"])
    document = upgrade(plan, Pip(world.site))
    actions = {
        row["name"]: row["action"] for row in document["service_venvs"][0]["optional_packages"]
    }
    assert actions == {"tessera-alpha": "reinstalled", "tessera-beta": "installed"}


def test_a_package_the_release_does_not_have_is_refused_before_a_stop(world):
    pip = Pip(world.site)
    document = upgrade(world.plan(install_optional_packages=["tessera-typo"]), pip)
    assert document["preflight"]["blocking"] == [
        "install_optional_packages (not in the release: tessera-typo)"
    ]
    assert pip.calls == []


def test_an_added_package_needs_a_venv_to_go_into(world):
    with pytest.raises(PlanError):
        world.plan(service_venv=None, install_optional_packages=["tessera-beta"])

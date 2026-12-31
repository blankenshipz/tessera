"""``deploy-upgrade``: a service on an editable install is verified against its checkout, a running
unit is never left on older code silently, and an install that would fail is refused before a stop.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from test_deploy_upgrade import Fakes, steps
from test_deploy_upgrade_running_code import (
    AGENT_HOST,
    UNITS,
    agent_host,
    host,  # noqa: F401 - fixture
    plan_for,
    two_services,
    upgrade,
    write,
)
from test_deploy_venv_identity import building_venv, install, make_wheel, real_venv

from tessera_control import (
    deploy_install_preflight,
    deploy_service_state,
    deploy_upgrade,
    deploy_upgrade_cli,
)
from tessera_control import deploy_venv_identity as identity
from tessera_control.deploy_upgrade_plan import SUCCESS_RESULTS, load_plan

LOCAL = UNITS["local-control"]


def editable_venv(host, *, text="new", age=5000, checkout="dev"):  # noqa: F811
    """A virtualenv whose tessera_control is an editable install of ``<root>/<checkout>``."""
    source = host.root / checkout
    module = write(source / "src" / "tessera_control" / "__init__.py", f"RELEASE = {text!r}\n")
    venv = host.root / "editable"
    write(venv / "pyvenv.cfg", "version = 3.12\n")
    write(venv / "bin" / "python").chmod(0o755)
    site = venv / "lib" / "python3.12" / "site-packages"
    info = site / "tessera_control-1.0.dist-info"
    url = {"url": f"file://{source}", "dir_info": {"editable": True}}
    files = [
        write(site / "__editable__.tessera_control-1.0.pth", f"{source}/src\n"),
        write(info / "direct_url.json", json.dumps(url)),
        write(info / "RECORD", "__editable__.tessera_control-1.0.pth,,\n"),
        module,
    ]
    for path in files:
        os.utime(path, (host.now - age,) * 2)
    return venv, source


def mixed_host(host, **editable):  # noqa: F811
    """``control`` on a virtualenv the plan installs, ``local-control`` on an editable one."""
    venv = host.venv()
    host.unit(UNITS["control"], venv)
    other, source = editable_venv(host, **editable)
    host.unit(LOCAL, other)
    return plan_for(host), venv, source


def with_venv(host, venv, **fields):  # noqa: F811
    path = host.root / "plan" / "plan.json"
    document = json.loads(path.read_text())
    document["services"][0]["venv"] = str(venv)
    path.write_text(json.dumps(document | fields))
    return load_plan(path)


def change_plan(host, **fields):  # noqa: F811
    path = host.root / "plan" / "plan.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | fields))
    return load_plan(path)


def rows(document):
    return {row["unit"]: row for row in document["service_processes"]}


# -- editable installs ------------------------------------------------------------------------


def test_an_editable_install_of_the_release_is_verified(host):  # noqa: F811
    _plan, venv, source = mixed_host(host)
    # Untracked data and bytecode in a checkout are not a difference.
    write(source / "src" / "tessera_control" / "notes.txt", "x")
    os.utime(source / "src" / "tessera_control" / "notes.txt", (host.now - 5000,) * 2)
    write(source / "src" / "tessera_control" / "__pycache__" / "a.cpython-312.pyc", "x")
    document = upgrade(host, with_venv(host, venv))
    assert document["result"] == "ok", document["steps"]
    row = rows(document)[LOCAL]
    assert (row["status"], row["ok"], row["reason"]) == ("current", True, None)
    assert (row["editable"], row["checkout"]) == (True, str(source))
    assert row["installed_at"] < row["started_at"]
    control = rows(document)[UNITS["control"]]
    assert (control["editable"], control["checkout"], control["ok"]) == (False, None, True)
    assert not document.get("warnings")


def test_an_editable_checkout_that_is_not_the_release_is_refused_with_the_file(host):  # noqa: F811
    _plan, venv, source = mixed_host(host, text="old")
    document = upgrade(host, with_venv(host, venv))
    [blocking] = document["preflight"]["blocking"]
    assert blocking.startswith("service.local-control.venv (tessera-local-control.service runs an")
    assert f"editable install of the checkout {source}" in blocking
    assert "changed tessera_control/__init__.py" in blocking
    assert host.calls == []

    document = upgrade(host, with_venv(host, venv, allow_undeclared_venvs=True))
    assert document["result"] == "ok_with_warnings"
    assert any("allowed by allow_undeclared_venvs" in w for w in document["warnings"])


def test_a_checkout_edited_after_the_restart_is_stale(host):  # noqa: F811
    _plan, venv, source = mixed_host(host)

    def edit(name):
        if name == LOCAL:
            module = source / "src" / "tessera_control" / "__init__.py"
            os.utime(module, (host.now + 5,) * 2)

    host.on_start = edit
    document = upgrade(host, with_venv(host, venv))
    assert document["failed_step"] == "verify-services"
    row = rows(document)[LOCAL]
    assert (row["status"], row["ok"], row["editable"]) == ("stale", False, True)
    assert "newest source file of the checkout" in row["reason"]


def test_a_checkout_changed_during_the_deploy_is_not_the_release(host):  # noqa: F811
    _plan, venv, source = mixed_host(host)
    module = source / "src" / "tessera_control" / "__init__.py"

    def edit(name):
        module.write_text("RELEASE = 'edited'\n")
        os.utime(module, (host.now - 5000,) * 2)

    host.on_start = edit
    document = upgrade(host, with_venv(host, venv))
    assert document["failed_step"] == "verify-services"
    row = rows(document)[LOCAL]
    assert row["status"] == "not_the_release"
    assert "content_mismatch: changed tessera_control/__init__.py" in row["reason"]


def test_an_unresolved_editable_install_is_not_ok_and_says_why(host):  # noqa: F811
    _plan, venv, source = mixed_host(host)
    shutil.rmtree(source)
    document = upgrade(host, with_venv(host, venv))
    assert document["result"] == "ok_with_warnings", document["steps"]
    row = rows(document)[LOCAL]
    assert (row["status"], row["ok"]) == ("editable_unresolved", False)
    assert (row["editable"], row["checkout"]) == (True, None)
    assert "whose checkout cannot be found (no .pth file names" in row["reason"]
    assert row["reason"] in document["warnings"]


def test_a_real_editable_install_is_resolved_and_compared(tmp_path):
    source, venv = tmp_path / "checkout", tmp_path / "venv"
    write(source / "src" / "tessera_control" / "__init__.py", "A = 1\n")
    write(
        source / "pyproject.toml",
        '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n'
        '[project]\nname = "tessera-control"\nversion = "1.0"\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n',
    )
    building_venv(venv)
    argv = [str(venv / "bin" / "python"), "-m", "pip", "install", "--no-index", "--no-deps"]
    argv += ["--no-build-isolation", "-e", str(source)]
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    found = identity.editable_install(str(venv))
    assert (found.root, found.checkout) == (str(source / "src"), str(source))
    assert not identity.holds_core(str(venv))
    assert identity.editable_check(found.root, str(source)) == (None, None)
    newest = max(p.stat().st_mtime for p in (source / "src" / "tessera_control").glob("*.py"))
    assert identity.installed_at(str(venv)) >= newest
    write(tmp_path / "release" / "src" / "tessera_control" / "__init__.py", "A = 2\n")
    error, files = identity.editable_check(found.root, str(tmp_path / "release"))
    assert (error, files.rows()) == (
        "content_mismatch",
        [{"path": "tessera_control/__init__.py", "kind": "changed"}],
    )
    # Nothing to compare with proves nothing.
    assert identity.editable_check(found.root, str(tmp_path / "none"))[0] == "source_unreadable"


# -- units the plan does not restart ----------------------------------------------------------


def test_a_unit_named_as_not_restarted_blocks_when_its_code_is_replaced(host):  # noqa: F811
    venv = two_services(host)
    host.unit(UNITS["agents"], venv, command=f"{AGENT_HOST} /m.json")
    left = {"service_venv": str(venv), "units_not_restarted": [UNITS["agents"]]}
    document = upgrade(host, plan_for(host, **left))
    [blocking] = document["preflight"]["blocking"]
    assert blocking.startswith("units.tessera-agents.service (running, named in")
    assert "stop_argv and restart_argv" in blocking and "allow_stale_units" in blocking
    assert host.calls == []

    document = upgrade(host, change_plan(host, allow_stale_units=True))
    assert document["result"] == "ok_with_warnings", document["steps"]
    row = rows(document)[UNITS["agents"]]
    assert (row["status"], row["ok"], row["service"]) == ("stale", False, None)


def test_a_named_unit_on_current_code_of_its_own_needs_no_opt_in(host):  # noqa: F811
    venv = two_services(host)
    host.unit("tessera-other.service", host.venv("other"), started=host.now - 100)
    fields = {"service_venv": str(venv), "units_not_restarted": ["tessera-other.service"]}
    assert upgrade(host, plan_for(host, **fields))["result"] == "ok"
    host.start("tessera-other.service", host.now - 9000)
    [blocking] = upgrade(host, change_plan(host), False)["preflight"]["blocking"]
    assert "it runs older code" in blocking


def test_agents_in_the_services_are_restarted_verified_and_get_a_manifest(host):  # noqa: F811
    path, plan = agent_host(host)
    document = upgrade(host, plan)
    assert document["result"] == "ok", document["steps"]
    did = host.did()
    assert did.index("stop tessera-agents") < did.index("pip install") < did.index("manifest")
    assert did.index("manifest") < did.index("start tessera-agents")
    row = rows(document)[UNITS["agents"]]
    assert (row["service"], row["status"], row["ok"]) == ("agents", "current", True)
    assert document["agent_manifest"]["ok"] and json.loads(path.read_text()) == host.manifest


# -- the receipt's result ---------------------------------------------------------------------


def test_a_run_with_warnings_counts_as_finished(host, monkeypatch, capsys):  # noqa: F811
    _plan, venv, source = mixed_host(host)
    shutil.rmtree(source)
    plan = with_venv(host, venv)
    document = upgrade(host, plan)
    assert document["result"] == "ok_with_warnings" and document["failed_step"] is None
    assert set(SUCCESS_RESULTS) == {"ok", "ok_with_warnings"}
    receipt = deploy_upgrade.write_receipt(plan, document)
    with pytest.raises(deploy_upgrade.ResumeRefused, match="the recorded run finished"):
        deploy_upgrade.resume_upgrade(plan, receipt, "smoke", probe=Fakes().probe)

    monkeypatch.setattr(deploy_upgrade, "run_upgrade", lambda *a, **k: document)
    arguments = _Arguments(
        plan=host.root / "plan" / "plan.json",
        execute=False,
        resume_from=None,
        receipt=None,
        report_file=None,
        format="text",
    )
    assert deploy_upgrade_cli.run(arguments) == 0
    assert "ok_with_warnings" in capsys.readouterr().out


class _Arguments(SimpleNamespace):
    """Parsed arguments; the options not named here were not given."""

    def __getattr__(self, name):
        return False


# -- the install, checked before a stop -------------------------------------------------------


def site_of(venv):
    return venv / "lib" / "python3.12" / "site-packages"


def test_a_file_pip_would_leave_behind_is_refused_before_a_stop(host):  # noqa: F811
    venv = two_services(host)
    write(site_of(venv) / "tessera_control" / "left_over.py", "OLD = 1\n")
    document = upgrade(host, plan_for(host, service_venv=str(venv)))
    assert document["failed_step"] == "preflight" and host.calls == []
    [blocking] = document["preflight"]["blocking"]
    assert blocking.startswith(f"service_venv.0.content ({venv}: ")
    assert "extra tessera_control/left_over.py" in blocking and "OLD" not in blocking


@pytest.mark.parametrize("damage", ["symlink", "pip", "record", "source"])
def test_what_would_fail_the_install_is_refused_before_a_stop(host, monkeypatch, damage):  # noqa: F811
    venv = two_services(host)
    plan = plan_for(host, service_venv=str(venv))
    if damage == "symlink":
        (site_of(venv) / "tessera_control" / "linked.py").symlink_to("/dev/null")
        expected = "symlink tessera_control/linked.py"
    elif damage == "pip":
        query = host.query
        monkeypatch.setattr(
            host, "query", lambda argv, timeout: (1, "") if "pip" in argv else query(argv, timeout)
        )
        expected = f"service_venv.0.pip ({venv}: its python cannot run pip, exit 1)"
    elif damage == "record":
        (site_of(venv) / "tessera_control-1.0.dist-info" / "RECORD").unlink()
        expected = f"service_venv.0.record ({venv}: no readable RECORD"
    else:
        (host.source / "src" / "tessera_control" / "link.py").symlink_to("/dev/null")
        expected = "install_source (source_unreadable"
    document = upgrade(host, plan)
    assert document["failed_step"] == "preflight" and host.calls == []
    assert any(expected in text for text in document["preflight"]["blocking"]), document


def problems(venv, source, *optional):
    plan = SimpleNamespace(
        venvs=(str(venv),), release_source=str(source), install_optional_packages=list(optional)
    )
    return deploy_install_preflight.problems(plan, str(source), deploy_service_state.default_query)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
def test_a_virtualenv_this_user_cannot_write_is_refused(host):  # noqa: F811
    venv = two_services(host)
    query = host.query
    package = site_of(venv) / "tessera_control"
    package.chmod(0o555)
    plan = SimpleNamespace(
        venvs=(str(venv),), release_source=str(host.source), install_optional_packages=[]
    )
    try:
        found = deploy_install_preflight.problems(plan, str(host.source), query)
    finally:
        package.chmod(0o755)
    [text] = found
    assert "service_venv.0.writable" in text and "tessera_control" in text


def test_a_healthy_real_virtualenv_passes_and_a_leftover_is_the_same_mismatch(tmp_path):
    """Real pip: the preflight predicts exactly what the comparison after the install finds."""
    core = "tessera_control"
    old = {f"{core}/__init__.py": "", f"{core}/gone.py": "", f"{core}/old.json": "{}"}
    new = {f"{core}/__init__.py": "A = 1\n", f"{core}/added.py": ""}
    venv = tmp_path / "venv"
    site = real_venv(venv)
    assert install(venv, make_wheel(tmp_path / "old", old)).ok
    wheel = make_wheel(tmp_path / "new", new)
    write(site / core / "__pycache__" / "gone.cpython-312.pyc", "x")
    write(site / core / ".hidden", "x")
    before = sorted((str(p), p.lstat().st_mtime_ns) for p in site.rglob("*"))
    # Files the old release recorded are removed by pip, so they are no finding; nor is a file
    # the new release writes itself.
    assert problems(venv, wheel) == []
    assert sorted((str(p), p.lstat().st_mtime_ns) for p in site.rglob("*")) == before
    write(site / core / "added.py", "unrecorded\n")
    assert problems(venv, wheel) == []

    write(site / core / "left_over.py", "x")
    [text] = problems(venv, wheel)
    assert "extra tessera_control/left_over.py" in text and "added.py" not in text
    result = install(venv, wheel)
    assert (result.ok, result.error_class) == (False, "content_mismatch")
    assert result.mismatch.rows() == [{"path": f"{core}/left_over.py", "kind": "extra"}]

    (site / core / "left_over.py").unlink()
    assert problems(venv, wheel) == []
    assert install(venv, wheel).ok


# -- which files differ -----------------------------------------------------------------------


def test_the_install_row_names_the_files_that_differ(host, monkeypatch):  # noqa: F811
    venv = two_services(host)
    runner = host.runner

    def bad_pip(argv, timeout):
        done = runner(argv, timeout)
        if "install" in argv:
            write(site_of(venv) / "tessera_control" / "__init__.py", "SECRET = 'value'\n")
            write(site_of(venv) / "tessera_control" / "extra.py", "")
        return done

    monkeypatch.setattr(host, "runner", bad_pip)
    document = upgrade(host, plan_for(host, service_venv=str(venv)))
    assert document["failed_step"] == f"install-venv:{venv}"
    [row] = document["service_venvs"]
    assert row["error_class"] == "content_mismatch" and row["mismatched_total"] == 2
    assert row["mismatched_files"] == [
        {"path": "tessera_control/__init__.py", "kind": "changed"},
        {"path": "tessera_control/extra.py", "kind": "extra"},
    ]
    detail = next(s["detail"] for s in document["steps"] if s["step"].startswith("install-venv:"))
    assert "changed tessera_control/__init__.py, extra tessera_control/extra.py" in detail
    assert "SECRET" not in json.dumps(document)
    assert "start tessera-control" not in host.did() and not dict(steps(document)).get("start")


def test_the_named_files_are_bounded_relative_and_printable(tmp_path):
    source, site = tmp_path / "source", tmp_path / "venv" / "lib" / "python3.12" / "site-packages"
    for name in ("__init__.py", "absent.py"):
        write(source / "src" / "tessera_control" / name)
    write(site / "tessera_control" / "__init__.py")
    (site / "tessera_control" / "a_link").symlink_to("/dev/null")
    for index in range(40):
        write(site / "tessera_control" / f"x{index:02}\n.py")
    error, files = identity.content_check(str(tmp_path / "venv"), str(source))
    assert error == identity.content_error(str(tmp_path / "venv"), str(source))
    assert error == "content_mismatch" and files.total == 42
    named = files.rows()
    assert len(named) == identity.MAX_NAMED_FILES
    assert named[:3] == [
        {"path": "tessera_control/a_link", "kind": "symlink"},
        {"path": "tessera_control/absent.py", "kind": "missing"},
        {"path": "tessera_control/x00?.py", "kind": "extra"},
    ]
    assert files.text().endswith("and 37 more")

"""A service venv is proven to hold the installed release, with real venvs and real pip."""

from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import os
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tessera_control import deploy_services
from tessera_control import deploy_venv_identity as identity

REPO = Path(__file__).resolve().parents[1]
VERSION = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
OFFLINE = ["--no-index", "--no-deps", "--no-compile"]


def offline_runner(calls):
    """The production runner; pip only gains the flags that keep it off the network."""

    def runner(argv, timeout):
        calls.append(list(argv))
        if argv[1:4] == ["-m", "pip", "install"]:
            argv = [*argv[:-1], *OFFLINE, "--no-build-isolation", argv[-1]]
        return deploy_services.default_runner(argv, timeout)

    return runner


def install(venv, source, calls=None):
    services = [SimpleNamespace(name="reasoning", venv=str(venv))]
    [result] = deploy_services.install_service_venvs(
        services,
        str(source),
        offline_runner([] if calls is None else calls),
        timeout=600,
        expected_version=VERSION,
    )
    return result


def real_venv(path):
    subprocess.run([sys.executable, "-m", "venv", str(path)], check=True, capture_output=True)
    [site] = path.glob("lib/python*/site-packages")
    return site


def make_wheel(directory, files):
    """A minimal valid tessera-control wheel holding ``files``."""
    directory.mkdir(exist_ok=True)
    info = f"tessera_control-{VERSION}.dist-info"
    contents = {
        **files,
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: tessera-control\nVersion: {VERSION}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
        "Tag: py3-none-any\n",
    }
    record = ""
    for name, text in contents.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b"=")
        record += f"{name},sha256={digest.decode()},{len(text.encode())}\n"
    contents[f"{info}/RECORD"] = record + f"{info}/RECORD,,\n"
    path = directory / f"tessera_control-{VERSION}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in contents.items():
            archive.writestr(name, text)
    return path


# -- the real package in a real venv ---------------------------------------------------------


def real_checkout(source):
    """The parts of this repository that the build needs, without any build output."""
    source.mkdir()
    ignore = shutil.ignore_patterns("__pycache__", "*.egg-info", "node_modules", "build")
    shutil.copytree(REPO / "src", source / "src", ignore=ignore)
    text = (REPO / "pyproject.toml").read_text()
    # The documentation data files are irrelevant here and need the whole repository.
    head, _, rest = text.partition("[tool.setuptools.data-files]")
    (source / "pyproject.toml").write_text(head + rest[rest.index("[tool.setuptools.packages") :])
    for name in ("README.md", "LICENSE"):
        shutil.copy(REPO / name, source / name)
    return source


def building_venv(venv):
    """A real venv that holds the build backend, which an offline build needs."""
    site = real_venv(venv)
    for file in importlib.metadata.distribution("setuptools").files or []:
        if ".." not in file.parts and "__pycache__" not in file.parts:
            target = site / file
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(file.locate(), target)
    return site


def test_the_real_package_installs_reads_back_and_matches(tmp_path):
    source, venv = real_checkout(tmp_path / "checkout"), tmp_path / "venv"
    site = building_venv(venv)

    # Before the install there is nothing to read back: the name is really looked up.
    code, _ = deploy_services.default_runner(
        [deploy_services.venv_python(str(venv)), "-c", deploy_services._VERSION_CODE], 60
    )
    assert code != 0

    result = install(venv, source)
    assert (result.ok, result.version, result.error_class) == (True, VERSION, None)
    code, out = deploy_services.default_runner(
        [deploy_services.venv_python(str(venv)), "-c", deploy_services._VERSION_CODE], 60
    )
    assert (code, out.strip()) == (0, VERSION)
    assert identity.content_error(str(venv), str(source)) is None

    # The version still reads back, but the content is no longer the source's.
    module = site / "tessera_control" / "deploy_services.py"
    module.write_text(module.read_text() + "# stale\n")
    assert identity.content_error(str(venv), str(source)) == "content_mismatch"


def test_stale_build_output_in_the_checkout_is_not_installed(tmp_path):
    source, venv = real_checkout(tmp_path / "checkout"), tmp_path / "venv"
    site = building_venv(venv)
    stale = source / "build" / "lib" / "tessera_control" / "removed_last_release.py"
    write_tree(stale.parent, {"__init__.py": "", stale.name: "STALE = True\n"})
    before = sorted(source.rglob("*"))

    calls = []
    result = install(venv, source, calls)
    assert (result.ok, result.version, result.error_class) == (True, VERSION, None)
    assert (site / "tessera_control" / "deploy_services.py").is_file()
    assert not (site / "tessera_control" / stale.name).exists()
    # Built elsewhere: the checkout is untouched and the copy is gone.
    assert sorted(source.rglob("*")) == before
    [built_from] = [call[-1] for call in calls if "pip" in call]
    assert built_from != str(source) and not os.path.exists(built_from)


def test_a_wheel_of_the_same_version_really_replaces_a_stale_install(tmp_path):
    old = make_wheel(tmp_path / "old", {"tessera_control/__init__.py": "RELEASE = 'old'\n"})
    new = make_wheel(tmp_path / "new", {"tessera_control/__init__.py": "RELEASE = 'new'\n"})
    venv = tmp_path / "venv"
    site = real_venv(venv)
    calls = []
    assert install(venv, old, calls).ok
    assert not any("--force-reinstall" in call for call in calls)

    # pip alone keeps the old files because the version is the same.
    def without_force(argv, timeout):
        if "--force-reinstall" in argv:
            return 0, ""
        return offline_runner([])(argv, timeout)

    [stale] = deploy_services.install_service_venvs(
        [SimpleNamespace(name="reasoning", venv=str(venv))], str(new), without_force, timeout=600
    )
    assert (stale.ok, stale.version, stale.error_class) == (False, VERSION, "content_mismatch")

    result = install(venv, new, calls)
    assert result.ok and result.error_class is None
    assert "new" in (site / "tessera_control" / "__init__.py").read_text()
    assert sum("--force-reinstall" in call for call in calls) == 1


def test_metadata_in_the_working_directory_cannot_answer_for_the_venv(tmp_path, monkeypatch):
    info = tmp_path / f"tessera_control-{VERSION}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Name: tessera-control\nVersion: {VERSION}\n")
    real_python = tmp_path / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(real_python)],
        check=True,
        capture_output=True,
    )
    monkeypatch.chdir(tmp_path)
    code, _ = deploy_services.default_runner(
        [deploy_services.venv_python(str(real_python)), "-c", deploy_services._VERSION_CODE], 60
    )
    assert code != 0


# -- the comparison, on a small layout ---------------------------------------------------------

FILES = {
    "tessera_control/__init__.py": "",
    "tessera_control/api.py": "A = 1\n",
    "tessera_control/schema.json": "{}\n",
    "tessera_agent/__init__.py": "",
    "tessera_agent/sub/__init__.py": "",
    "tessera_agent/sub/run.py": "B = 1\n",
}


def write_tree(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.fixture
def layout(tmp_path):
    source, venv = tmp_path / "checkout", tmp_path / "venv"
    site = venv / "lib" / "python3.12" / "site-packages"
    write_tree(source / "src", FILES)
    write_tree(site, FILES)
    return SimpleNamespace(source=source, venv=venv, site=site)


def check(layout, source=None):
    return identity.content_error(str(layout.venv), str(source or layout.source))


def test_equal_content_passes_from_every_kind_of_source(layout, tmp_path):
    assert check(layout) is None
    assert check(layout, layout.source / "src") is None  # a flat checkout
    assert check(layout, make_wheel(tmp_path / "dist", FILES)) is None


@pytest.mark.parametrize("kind", ["checkout", "wheel"])
@pytest.mark.parametrize("name", ["tessera_control/api.py", "tessera_control/schema.json"])
def test_a_changed_file_is_a_mismatch(layout, tmp_path, kind, name):
    source = layout.source if kind == "checkout" else make_wheel(tmp_path / "dist", FILES)
    (layout.site / name).write_text("stale\n")
    assert check(layout, source) == "content_mismatch"


def test_missing_extra_and_absent_packages_are_mismatches(layout):
    run = layout.site / "tessera_agent" / "sub" / "run.py"
    run.unlink()
    assert check(layout) == "content_mismatch"
    run.write_text(FILES["tessera_agent/sub/run.py"])
    assert check(layout) is None
    extra = layout.site / "tessera_control" / "removed_last_release.py"
    extra.write_text("")
    assert check(layout) == "content_mismatch"
    extra.unlink()
    shutil.rmtree(layout.site / "tessera_agent")
    assert check(layout) == "content_mismatch"
    shutil.rmtree(layout.venv / "lib")
    assert check(layout) == "content_mismatch"


def test_bytecode_other_distributions_and_unshipped_files_are_not_compared(layout, tmp_path):
    write_tree(
        layout.site,
        {
            "tessera_control/__pycache__/api.cpython-312.pyc": "x",
            "tessera_control-0.1.0.dist-info/METADATA": "x",
            "tessera_connector_example/__init__.py": "x",
        },
    )
    # A checkout may hold data files and non-package scripts that the build does not ship.
    write_tree(
        layout.source / "src",
        {"tessera_control/NOTES.md": "x", "tessera_control/scripts/tool.py": "x"},
    )
    assert check(layout) is None
    # A wheel states exactly what ships.
    wheel = make_wheel(tmp_path / "dist", {**FILES, "tessera_control/more.json": "{}"})
    assert check(layout, wheel) == "content_mismatch"


def test_installed_symlinks_are_never_followed(layout):
    installed = layout.site / "tessera_control"
    shutil.rmtree(installed)
    installed.symlink_to(layout.source / "src" / "tessera_control")
    assert check(layout) == "content_mismatch"
    installed.unlink()
    write_tree(layout.site, FILES)
    api = installed / "api.py"
    api.unlink()
    api.symlink_to(layout.source / "src" / "tessera_control" / "api.py")
    assert check(layout) == "content_mismatch"


def test_pyvenv_cfg_picks_among_several_pythons(layout):
    write_tree(layout.venv / "lib/python3.11/site-packages", {"tessera_control/__init__.py": "old"})
    assert check(layout) == "content_mismatch"  # nothing says which one is used
    (layout.venv / "pyvenv.cfg").write_text("home = /usr/bin\nversion = 3.12.4\n")
    assert check(layout) is None
    (layout.venv / "pyvenv.cfg").write_text("version_info = 3.11\n")
    assert check(layout) == "content_mismatch"


def test_a_missing_source_is_skipped_and_an_unusable_one_is_not(layout, tmp_path):
    assert check(layout, tmp_path / "absent") is None
    archive = tmp_path / "tessera_control-0.1.0.tar.gz"
    archive.write_bytes(b"not a wheel")
    empty = tmp_path / "empty"
    empty.mkdir()
    assert check(layout, archive) == "source_unreadable"
    assert check(layout, empty) == "source_unreadable"
    (layout.source / "src" / "tessera_control" / "link.py").symlink_to("/etc/hostname")
    assert check(layout) == "source_unreadable"


def test_reads_are_bounded(layout, monkeypatch):
    monkeypatch.setattr(identity, "MAX_FILE_BYTES", 3)
    assert check(layout) == "source_unreadable"
    monkeypatch.undo()
    monkeypatch.setattr(identity, "MAX_FILES", 2)
    assert check(layout) == "source_unreadable"


def test_a_descriptor_is_closed_when_it_cannot_be_wrapped(layout, monkeypatch):
    opened = []

    def fdopen(descriptor, *args):
        opened.append(descriptor)
        raise OSError("no memory")

    with monkeypatch.context() as patch:
        patch.setattr(identity.os, "fdopen", fdopen)
        with pytest.raises(OSError, match="no memory"):
            identity._open_regular(str(layout.source / "src" / "tessera_control" / "api.py"))
    [descriptor] = opened
    with pytest.raises(OSError):
        os.fstat(descriptor)


# -- the temporary copy pip builds in ------------------------------------------------------------


@pytest.fixture
def temporary(tmp_path, monkeypatch):
    directory = tmp_path / "tmp"
    directory.mkdir()
    monkeypatch.setattr(identity.tempfile, "tempdir", str(directory))
    return directory


def test_the_copy_holds_the_source_and_no_build_output(layout, tmp_path, temporary):
    source = layout.source
    write_tree(
        source,
        {
            "pyproject.toml": "[project]\n",
            "deploy/check": "#!/bin/sh\n",
            "src/tessera_control/build/__init__.py": "",  # source, not output
            "build/lib/tessera_control/gone.py": "",
            "dist/old.whl": "",
            "src/tessera_control.egg-info/SOURCES.txt": "",
            "src/tessera_control/__pycache__/api.cpython-312.pyc": "",
            ".git/config": "",
            ".env": "SECRET=1\n",
            "venv/pyvenv.cfg": "",
            "venv/lib/big.py": "",
        },
    )
    (source / "deploy" / "check").chmod(0o755)
    write_tree(tmp_path / "outside", {"private.txt": "x"})
    (source / "linked").symlink_to(tmp_path / "outside")
    (source / "linked.txt").symlink_to(tmp_path / "outside" / "private.txt")
    os.mkfifo(source / "pipe")

    with identity.clean_source(str(source)) as copy:
        root = Path(copy)
        assert temporary in root.parents
        found = {str(path.relative_to(root)) for path in root.rglob("*") if not path.is_dir()}
        assert found == {f"src/{name}" for name in FILES} | {
            "pyproject.toml",
            "deploy/check",
            "src/tessera_control/build/__init__.py",
        }
        assert not (root / "linked").exists() and not (root / "venv").exists()
        assert os.access(root / "deploy" / "check", os.X_OK)
    assert list(temporary.iterdir()) == []
    assert (source / "build/lib/tessera_control/gone.py").exists()
    assert (tmp_path / "outside" / "private.txt").exists()


def test_a_temporary_directory_inside_the_checkout_is_not_copied(layout, monkeypatch):
    monkeypatch.setattr(identity.tempfile, "tempdir", str(layout.source))
    with identity.clean_source(str(layout.source)) as copy:
        assert [path.name for path in Path(copy).iterdir()] == ["src"]
    assert [path.name for path in layout.source.iterdir()] == ["src"]


def test_a_wheel_or_missing_source_is_not_copied(tmp_path, temporary):
    wheel = make_wheel(tmp_path / "dist", FILES)
    for source in (str(wheel), str(tmp_path / "absent")):
        with identity.clean_source(source) as path:
            assert path == source
            assert list(temporary.iterdir()) == []


@pytest.mark.parametrize("limit", ["MAX_COPY_ENTRIES", "MAX_COPY_BYTES", None])
def test_a_failed_copy_installs_nothing(layout, tmp_path, temporary, monkeypatch, limit):
    if limit is None:  # no usable temporary directory
        monkeypatch.setattr(identity.tempfile, "tempdir", str(tmp_path / "absent"))
    else:
        monkeypatch.setattr(identity, limit, 3)
    services = [
        SimpleNamespace(name="a", venv=str(layout.venv)),
        SimpleNamespace(name="b", venv=str(tmp_path / "second")),
    ]
    calls = []

    def runner(argv, timeout):
        calls.append(argv)
        return 0, "1.0\n"

    [result] = deploy_services.install_service_venvs(
        services, str(layout.source), runner, timeout=60, expected_version="1.0"
    )
    assert (result.venv, result.services, result.ok) == (str(layout.venv), ("a",), False)
    assert (result.version, result.error_class) == (None, "source_copy_failed")
    assert calls == []
    assert list(temporary.iterdir()) == []


def test_a_mismatch_stops_the_remaining_venvs(layout, tmp_path):
    (layout.site / "tessera_control" / "api.py").write_text("stale\n")
    services = [
        SimpleNamespace(name="a", venv=str(layout.venv)),
        SimpleNamespace(name="b", venv=str(tmp_path / "second")),
    ]
    calls = []

    def runner(argv, timeout):
        calls.append(argv)
        return 0, "1.0\n"

    results = deploy_services.install_service_venvs(
        services, str(layout.source), runner, timeout=60, expected_version="1.0"
    )
    assert [(r.ok, r.version, r.error_class) for r in results] == [
        (False, "1.0", "content_mismatch")
    ]
    assert not any("--force-reinstall" in call for call in calls)  # a checkout always reinstalls
    assert all(call[0].startswith(str(layout.venv) + os.sep) for call in calls)

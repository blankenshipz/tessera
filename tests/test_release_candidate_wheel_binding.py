"""The install smoke accepts only a wheel its build manifest records; refusals leave nothing."""

import hashlib
import json
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dev"))
import build_release_candidate as builder  # noqa: E402
import check_release_candidate as checker  # noqa: E402

EPOCH = 1767225600
WHEEL = "tessera_control-0.1.0rc1-py3-none-any.whl"


class ReachedInstall(Exception):
    pass


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    """A recorded wheel; creating the smoke's environment proves the hash check passed."""

    def reached(*args, **kwargs):
        raise ReachedInstall

    monkeypatch.setattr(checker.venv, "EnvBuilder", reached)
    wheel = tmp_path / "candidate" / WHEEL
    wheel.parent.mkdir()
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("tessera_control/__init__.py", "")
    record(wheel, wheel.parent / "manifest.json")
    return wheel


def record(wheel, path, **changes):
    row = {"path": wheel.name, "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}
    value = {"schema_version": "tessera-source-candidate-v1", "artifacts": [row]} | changes
    path.write_text(json.dumps(value))


def test_recorded_wheel_reaches_the_install(candidate, tmp_path):
    with pytest.raises(ReachedInstall):
        checker.smoke(candidate, tmp_path)


def test_explicit_manifest_replaces_the_default(candidate, tmp_path):
    (candidate.parent / "manifest.json").rename(tmp_path / "elsewhere.json")
    with pytest.raises(ValueError, match="missing"):
        checker.smoke(candidate, tmp_path)
    with pytest.raises(ReachedInstall):
        checker.smoke(candidate, tmp_path, tmp_path / "elsewhere.json")


def test_changed_wheel_is_refused(candidate, tmp_path):
    with zipfile.ZipFile(candidate, "a") as archive:
        archive.writestr("tessera_control/added.py", "")
    with pytest.raises(ValueError, match="hash differs"):
        checker.smoke(candidate, tmp_path)


@pytest.mark.parametrize(
    "text",
    ["", "not json", "[]", "{}", '{"schema_version": "other", "artifacts": []}'],
)
def test_malformed_manifest_is_refused(candidate, tmp_path, text):
    (candidate.parent / "manifest.json").write_text(text)
    with pytest.raises(ValueError, match="malformed"):
        checker.smoke(candidate, tmp_path)


@pytest.mark.parametrize("copies", [0, 2])
def test_wheel_must_be_listed_exactly_once(candidate, tmp_path, copies):
    path = candidate.parent / "manifest.json"
    rows = json.loads(path.read_text())["artifacts"] * copies
    record(candidate, path, artifacts=rows)
    with pytest.raises(ValueError, match="exactly once"):
        checker.smoke(candidate, tmp_path)


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "source"
    (root / "src/tessera_example").mkdir(parents=True)
    (root / "src/tessera_example/__init__.py").write_text("")
    (root / "README.md").write_text("fixture\n")
    (root / "LICENSE").write_text("fixture\n")
    (root / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=77,<82"]\n'
        'build-backend = "setuptools.build_meta"\n'
        '[project]\nname = "tessera-example"\nversion = "0.1.0"\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n'
    )
    return root


def test_real_build_manifest_binds_its_wheel(source, tmp_path):
    output = tmp_path / "out"
    result = builder.build(source, output, "0.1.0rc1", EPOCH, development=True)
    (wheel,) = output.glob("*.whl")
    data, manifest = checker.bound_wheel(wheel, output / "manifest.json")
    assert data == wheel.read_bytes() and manifest == result


def test_source_change_during_build_leaves_no_artifacts(source, tmp_path, monkeypatch):
    output, seen, original = tmp_path / "parent/out", [], builder.inputs

    def changing(root):
        if output.exists():
            seen.extend(output.glob("*.whl"))
            (root / "README.md").write_text("changed\n")
        return original(root)

    monkeypatch.setattr(builder, "inputs", changing)
    with pytest.raises(ValueError, match="not admitted"):
        builder.build(source, output, "0.1.0rc1", EPOCH, development=True)
    assert seen, "the wheel existed when the build was refused"
    assert not output.exists() and output.parent.is_dir()


def test_interrupted_build_leaves_no_artifacts(source, tmp_path, monkeypatch):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(builder.subprocess, "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        builder.build(source, tmp_path / "out", "0.1.0rc1", EPOCH, development=True)
    assert not (tmp_path / "out").exists()


def test_refusing_to_overwrite_keeps_the_existing_directory(source, tmp_path):
    output = tmp_path / "out"
    output.mkdir()
    (output / "earlier.whl").write_text("earlier candidate")
    with pytest.raises(ValueError, match="overwrite"):
        builder.build(source, output, "0.1.0rc1", EPOCH, development=True)
    assert (output / "earlier.whl").read_text() == "earlier candidate"

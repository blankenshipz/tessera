"""A Trading plan without a test-input tail dumps and digests exactly as before the tail existed.

The module's ``__init__`` at the commit before the tail was added (``BASE``) is read from git,
loaded under another module name, and compared byte for byte with the current module: the
canonical JSON of ``validate_experiment`` and of ``split_policy`` must be identical for the
test fixture plan and for the shipped example. No digest value is stored in the repository.

Where it runs: a git checkout that has ``packages/`` and the commit ``BASE`` (developer runs
and a full local run). The Compose CI shards do not run it: the image copies neither
``packages/`` nor ``.git``, so the comparison skips there with a reason naming what is missing.
A tree without the package source or without git metadata skips likewise, whether or not ``CI``
is set: there is nothing to compare. A git checkout that has the package source but lacks the
base commit (a shallow clone) skips locally and fails when the ``CI`` environment variable is
set. Any dump or digest mismatch is always an assertion failure.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from trading_package import SYNTHETIC_POLICY_REF, trading, trading_plan_content

BASE = "125d734a"
REPO = Path(__file__).resolve().parents[1]
INIT = "packages/tessera-trading/src/tessera_trading/__init__.py"
EXAMPLE = "packages/tessera-trading/src/tessera_trading/example_experiment.json"
CONFIG = {"experiment_ref": "rexp_" + "a" * 32 + "@" + "b" * 64}


def _unavailable(reason: str) -> None:
    if os.environ.get("CI"):
        pytest.fail(f"{reason}; under CI the base comparison must run (fetch the base commit)")
    pytest.skip(reason)


def _require_tree() -> None:
    """Skip, whatever ``CI`` says, when this tree has nothing to compare."""
    if not (REPO / INIT).is_file():
        pytest.skip(f"the tessera-trading package source is not in this tree ({INIT} is absent)")
    if not (REPO / ".git").exists():
        pytest.skip("this tree has no git metadata (.git is absent), so the base cannot be read")


def _git_show(path: str) -> str:
    if shutil.which("git") is None:
        _unavailable("git is not available")
    shown = subprocess.run(
        ["git", "-C", str(REPO), "show", f"{BASE}:{path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if shown.returncode != 0:
        _unavailable(f"base commit {BASE} is not available: {shown.stderr.strip()}")
    return shown.stdout


@pytest.fixture
def base_module(tmp_path):
    _require_tree()
    trading()  # puts the package source on sys.path for the base module's sibling imports
    source = tmp_path / "tessera_trading_before_tail.py"
    source.write_text(_git_show(INIT), encoding="utf-8")
    name = "tessera_trading_before_tail"
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # pydantic resolves postponed annotations through sys.modules
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(name, None)


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _policy(module, plan):
    return module.split_policy(CONFIG, resolve=lambda *_args: dict(plan))


def test_the_fixture_plan_dumps_and_splits_as_at_base(base_module):
    plan = trading_plan_content()
    assert "test_input_tail" not in plan
    head = trading()
    assert _canonical(head.validate_experiment(plan)) == _canonical(
        base_module.validate_experiment(plan)
    )
    assert _canonical(_policy(head, plan)) == _canonical(_policy(base_module, plan))


def test_the_shipped_example_dumps_and_splits_as_at_base(base_module):
    raw = json.loads((REPO / EXAMPLE).read_text(encoding="utf-8"))
    assert raw == json.loads(_git_show(EXAMPLE))
    head = trading()
    assert _canonical(head.validate_experiment(raw)) == _canonical(
        base_module.validate_experiment(raw)
    )
    # split_policy refuses the EXAMPLE status; compare the same content locked.
    locked = raw | {
        "status": "LOCKED",
        "status_note": "Synthetic test experiment.",
        "delisting_policy_ref": dict(SYNTHETIC_POLICY_REF),
    }
    assert _canonical(_policy(head, locked)) == _canonical(_policy(base_module, locked))


@pytest.mark.parametrize("with_package", [False, True], ids=["no-packages", "no-git"])
def test_a_tree_without_packages_or_git_skips_with_a_reason(tmp_path, monkeypatch, with_package):
    monkeypatch.setenv("CI", "true")
    if with_package:
        (tmp_path / INIT).parent.mkdir(parents=True)
        (tmp_path / INIT).write_text("", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path)
    with pytest.raises(pytest.skip.Exception) as skipped:
        _require_tree()
    expected = ".git is absent" if with_package else f"{INIT} is absent"
    assert expected in str(skipped.value)


@pytest.mark.parametrize("ci", [True, False], ids=["ci", "local"])
def test_a_checkout_missing_the_base_commit_fails_under_ci(tmp_path, monkeypatch, ci):
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True)
    (tmp_path / INIT).parent.mkdir(parents=True)
    (tmp_path / INIT).write_text("", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path)
    if ci:
        monkeypatch.setenv("CI", "true")
    else:
        monkeypatch.delenv("CI", raising=False)
    _require_tree()  # the tree is complete; only the base commit is missing
    expected = pytest.fail.Exception if ci else pytest.skip.Exception
    with pytest.raises(expected) as raised:
        _git_show(INIT)
    assert f"base commit {BASE} is not available" in str(raised.value)

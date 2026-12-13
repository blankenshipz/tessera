"""A Trading plan without a test-input tail dumps and digests exactly as before the tail existed.

The module's ``__init__`` at the commit before the tail was added (``BASE``) is read from git,
loaded under another module name, and compared byte for byte with the current module: the
canonical JSON of ``validate_experiment`` and of ``split_policy`` must be identical for the
test fixture plan and for the shipped example. No digest value is stored in the repository.
Skipped when git or the base commit is not available, except under CI (the ``CI`` environment
variable set), where it fails instead so a shallow clone cannot hide the check.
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

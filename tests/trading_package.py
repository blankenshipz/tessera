"""Test helper: make the separately distributed Trading module importable and "installed".

Trading ships as its own distribution (``packages/tessera-trading``), so a default
``tessera-control`` install has no Trading entry point. Tests that need it put the package
source on ``sys.path`` and add its entry point through ``research_modules._entry_points``.
"""

from __future__ import annotations

import hashlib
import importlib
import sys
from importlib.metadata import EntryPoint
from pathlib import Path
from types import ModuleType

import pytest

from tessera_control import research_modules

TRADING_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading" / "src"
TRADING_ENTRY_POINT = EntryPoint(
    name="trading", value="tessera_trading", group="tessera.research_modules"
)


def trading() -> ModuleType:
    """Import ``tessera_trading`` from the package source tree."""
    if str(TRADING_SRC) not in sys.path:
        sys.path.insert(0, str(TRADING_SRC))
    try:
        return importlib.import_module("tessera_trading")
    except ModuleNotFoundError:
        pytest.skip("the optional tessera-trading distribution is not installed")


def install_trading(monkeypatch, *extra: EntryPoint) -> ModuleType:
    """Patch discovery so Trading (and any ``extra`` entry points) look installed."""
    module = trading()
    real = research_modules._entry_points

    def entry_points(group: str):
        found = list(real(group))
        if group == "tessera.research_modules":
            names = {entry.name for entry in found}
            found += [e for e in (TRADING_ENTRY_POINT, *extra) if e.name not in names]
        return found

    monkeypatch.setattr(research_modules, "_entry_points", entry_points)
    research_modules._DISCOVERY.clear()
    return module


SYNTHETIC_POLICY_DIGEST = hashlib.sha256(b"synthetic-policy").hexdigest()
SYNTHETIC_POLICY_REF = {"policy_digest": SYNTHETIC_POLICY_DIGEST, "accept_assumed": False}


def trading_plan_content(**changes) -> dict:
    """A synthetic (non-EXAMPLE) Trading plan extension.

    It pins a synthetic delisting-policy digest: a LOCKED plan may not pin the EXAMPLE's
    all-zero placeholder or the resolver default.
    """
    return trading().example_experiment() | {
        "status": "LOCKED",
        "status_note": "Synthetic test experiment.",
        "delisting_policy_ref": dict(SYNTHETIC_POLICY_REF),
        **changes,
    }


def insert_locked_trading_plan(database_path, **changes) -> str:
    """Test-only: write a locked plan experiment with a ``trading`` extension straight into the
    control database and return its ``experiment_ref`` (``rexp_<id>@<content digest>``).

    Production locks go through the owner-only API; this keeps module tests independent of it.
    """
    import json
    import uuid

    from tessera_control.store import _connect, canonical_digest, utc_now

    experiment_id = "rexp_" + uuid.uuid4().hex
    extension = trading_plan_content(**changes)
    content = {"title": "Synthetic plan", "extensions": {"trading": extension}}
    digest = canonical_digest(content)
    now = utc_now()
    connection = _connect(Path(database_path))
    try:
        connection.execute(
            "INSERT INTO experiment_definitions (id, kind, title, org_id, created_at, created_by)"
            " VALUES (?, 'plan', 'Synthetic plan', 'org_local', ?, 'test')",
            (experiment_id, now),
        )
        connection.execute(
            """INSERT INTO experiment_definition_versions
            (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
             created_at, created_by, created_org_id, decided_at, decided_by)
            VALUES (?, ?, 1, 'locked', ?, ?, ?, ?, 'test', 'org_local', ?, 'test')""",
            (
                "rexver_" + uuid.uuid4().hex,
                experiment_id,
                json.dumps(content, sort_keys=True),
                digest,
                digest,
                now,
                now,
            ),
        )
        connection.commit()
    finally:
        connection.close()
    return f"{experiment_id}@{digest}"

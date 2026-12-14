"""Test helper: install the synthetic module (``tests/synthetic_research_module``).

Core's module governance, experiment, pin and check tests use this stand-in, so they run with
no optional distribution present. It has the same interface a real domain module has (see
``trading_package`` for the Trading one, used only by Trading's own tests). The module is a
test fixture and is never shipped.
"""

from __future__ import annotations

import importlib
from importlib.metadata import EntryPoint
from pathlib import Path
from types import ModuleType

from tessera_control import research_modules

SYNTHETIC_ENTRY_POINT = EntryPoint(
    name="synthetic", value="synthetic_research_module", group="tessera.research_modules"
)


def synthetic() -> ModuleType:
    """Import the synthetic module from the tests directory."""
    return importlib.import_module("synthetic_research_module")


def install_synthetic(monkeypatch, *extra: EntryPoint) -> ModuleType:
    """Patch discovery so the synthetic module (and any ``extra`` entry points) look installed."""
    module = synthetic()
    real = research_modules._entry_points

    def entry_points(group: str):
        found = list(real(group))
        if group == "tessera.research_modules":
            names = {entry.name for entry in found}
            found += [e for e in (SYNTHETIC_ENTRY_POINT, *extra) if e.name not in names]
        return found

    monkeypatch.setattr(research_modules, "_entry_points", entry_points)
    research_modules._DISCOVERY.clear()
    return module


def synthetic_plan_content(**changes) -> dict:
    """A synthetic (non-EXAMPLE) plan extension of the synthetic module."""
    return synthetic().example_experiment() | {
        "status": "LOCKED",
        "status_note": "Synthetic test experiment.",
        **changes,
    }


def insert_locked_synthetic_plan(database_path, **changes) -> str:
    """Test-only: write a locked plan experiment with a ``synthetic`` extension straight into the
    control database and return its ``experiment_ref`` (``rexp_<id>@<content digest>``).

    Production locks go through the owner-only API; this keeps module tests independent of it.
    """
    import json
    import uuid

    from tessera_control.store import _connect, canonical_digest, utc_now

    experiment_id = "rexp_" + uuid.uuid4().hex
    extension = synthetic_plan_content(**changes)
    content = {"title": "Synthetic plan", "extensions": {"synthetic": extension}}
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

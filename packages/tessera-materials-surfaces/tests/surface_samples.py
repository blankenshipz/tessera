"""Synthetic evidence of every kind, and a control instance that serves it."""

from __future__ import annotations

import functools
import hashlib
import json
import sqlite3
from pathlib import Path

import cascade_samples
import lab_samples
from fastapi.testclient import TestClient
from tessera_materials import MODULE_ID
from tessera_materials_surfaces import PREFIX, api
from tessera_materials_surfaces.evidence import RECORDS_DIRECTORY, MemoryEvidence, Pins

from tessera_control import research_modules, trading_plugins
from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.research_data_config import CONFIG_FILE, write_private
from tessera_control.store import initialize_state

NAMES = (
    "structures",
    "hull-claims",
    "hazard-screens",
    "holdout-splits",
    "cascade-runs",
    "lab-reconciliations",
    "plugins",
)
NOW = cascade_samples.NOW
dump = lab_samples.dump


def structure(name="parent", occupancy=1.0, a=4.0, **changes):
    return dump(cascade_samples.structure(a=a, occupancy=occupancy, structure_id=name, **changes))


def ordered_child(name="child", parent="parent"):
    value = structure(name) | {"representation": "ordered_approximation"}
    value["origin"] |= {"parent_structure_id": parent, "enumeration_method": "synthetic-enum/1"}
    return value


def grouped_disorder():
    value = structure("grouped", occupancy=0.5)
    value["sites"][1] |= {
        "species": [
            {"symbol": "O", "occupancy": 0.5, "disorder_group": "A"},
            {"symbol": "S", "occupancy": 0.25, "disorder_group": "B"},
        ],
        "vacancy": None,
    }
    return value


def hull():
    return cascade_samples.hull(cascade_samples.dft_method())


def novelty():
    return {
        "candidate_id": "cand-1",
        "found_in_reference_set": False,
        "reference_set_id": "synthetic-set",
        "reference_set_version": "1",
        "reference_set_date": "2026-01-01",
        "matching_method": "synthetic matcher",
    }


def screen():
    return {"subject": dump(cascade_samples.SUBJECT), "screen": dump(cascade_samples.SCREEN)}


def split(**changes):
    rows = [
        {
            "candidate_id": f"secret-{partition}",
            "partition": partition,
            "chemical_system": system,
            "polymorph_group": f"group-{system}",
            "parent_framework": f"framework-{system}",
        }
        for partition, system in (
            ("train", "O-Zn"),
            ("validation", "Cu-O"),
            ("sealed_holdout", "C"),
        )
    ]
    return {"split_id": "split-1", "records": rows} | changes


@functools.cache
def _run() -> str:
    outputs = cascade_samples.run(3)
    decisions = [cascade_samples.decide(outputs[: level + 1], level) for level in range(3)]
    decisions.append(cascade_samples.decide(outputs, 3, **cascade_samples.clearance(outputs[-1])))
    return json.dumps(
        {
            "run_id": "run-1",
            "spec": dump(cascade_samples.SPEC),
            "outputs": [dump(item) for item in outputs],
            "decisions": [dump(item) for item in decisions],
        }
    )


def cascade_run():
    return json.loads(_run())


def lab(state="target_phase", phase="target", **changes):
    batch = lab_samples.reconciled(state)
    return {
        "reconciliation": dump(batch),
        "assays": [lab_samples.assay(batch, phase, **changes)],
    }


def records():
    return {
        "structures": [
            structure("parent", occupancy=0.5),
            ordered_child(),
            structure("twin"),
            grouped_disorder(),
        ],
        "hull-claims": [
            {"claim_type": "hull", "claim": hull()},
            {
                "claim_type": "stability",
                "claim": {"label": "stable", "threshold_ev_per_atom": 0.025, "hull": hull()},
            },
            {"claim_type": "novelty", "claim": novelty()},
        ],
        "hazard-policies": [dump(cascade_samples.POLICY)],
        "hazard-screens": [screen()],
        "holdout-splits": [split()],
        "cascade-runs": [cascade_run()],
        "lab-reconciliations": [lab()],
    }


PINS = Pins(
    hazard_policy_digest=cascade_samples.POLICY.digest,
    cascade_spec_digest=cascade_samples.SPEC.digest,
)


def evidence(pins=PINS, **kinds):
    """Every kind of record, with ``hull_claims=[...]`` style replacements."""
    changed = {name.replace("_", "-"): value for name, value in kinds.items()}
    return MemoryEvidence(records() | changed, pins)


def publish(root: Path, value=None) -> None:
    for kind, items in (value or records()).items():
        folder = root / RECORDS_DIRECTORY / kind
        folder.mkdir(parents=True)
        for number, item in enumerate(items):
            (folder / f"{number:04d}.json").write_text(json.dumps(item), "utf-8")


def digests(root: Path) -> dict[str, tuple[str, int]]:
    return {
        str(path.relative_to(root)): (
            hashlib.sha256(path.read_bytes()).hexdigest(),
            path.stat().st_mtime_ns,
        )
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class Instance:
    """A real control app over temporary state, with the router mounted as a host would.

    ``enabled`` stands in for an approved enable proposal, and the plan for a locked one.
    """

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.enabled = True
        monkeypatch.setattr(
            research_modules, "module_ids", lambda: (MODULE_ID,) if self.enabled else ()
        )
        self.plan = {
            "hazard_screen": {"policy_digest": PINS.hazard_policy_digest},
            "cascade": {"spec_digest": PINS.cascade_spec_digest},
        }
        monkeypatch.setattr(
            trading_plugins, "locked_plan_extension", lambda _path, module_id: self.plan
        )
        self.state = tmp_path / "state"
        self.database, self.header = initialize_state(self.state)
        self.data_root = tmp_path / "data"
        self.data_root.mkdir(mode=0o700)
        write_private(self.state / CONFIG_FILE, json.dumps({"data_root": str(self.data_root)}))
        publish(self.data_root)
        self.app = create_app(self.state)
        self.app.include_router(api.build_router())
        self.client = TestClient(self.app, raise_server_exceptions=False)
        name, value = self.header.read_text().strip().split(": ", 1)
        self.owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}

    def get(self, name: str, headers=None):
        headers = self.owner if headers is None else headers
        return self.client.get(f"{PREFIX}/{name}", headers=headers)

    def database_text(self) -> str:
        connection = sqlite3.connect(self.database.absolute().as_uri() + "?mode=ro", uri=True)
        try:
            return "\n".join(connection.iterdump())
        finally:
            connection.close()

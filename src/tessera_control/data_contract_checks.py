"""Admission checks of a plan's ``data_contract``: which cuts a fold stage may read.

``availability.check_spec_availability`` calls ``check_spec`` last. When the locked plan of the
spec's module declares a contract, every dated-rows snapshot input of a fold stage, or of a stage
feeding one, must be the cut the plan describes:

* ``cut_mode_not_planned``: the cut's ``mode`` is not the contract's ``cut_mode``;
* ``cut_fields_not_planned``: the cut carries a field the contract excludes for its connector, or
  does not state a field filter for a connector that has exclusions.

A v1 (inline) manifest records no field filter, and one without ``sources`` names no connector.
Neither can show that an excluded field is absent, so both are refused when it matters.
``cut_format`` is not checked: the contract's admission rule names only the two codes above.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any

from .availability import DATED_ROWS_INVALID, AvailabilityRefused, _declared_policy

CUT_MODE_NOT_PLANNED = "cut_mode_not_planned"
CUT_FIELDS_NOT_PLANNED = "cut_fields_not_planned"


def check_spec(connection: sqlite3.Connection, spec: Any) -> None:
    """Refuse (``AvailabilityRefused``) a cut that breaks the plan's data contract. Nothing is
    checked without a module, a locked plan, a declared contract or a fold stage."""
    module_id = getattr(spec, "module_id", None)
    if module_id is None:
        return
    inputs = _fold_snapshot_inputs(tuple(getattr(spec, "stages", None) or ()))
    if not inputs:
        return
    contract = _contract(connection, module_id)
    if contract is None:
        return
    for stage_key, item in inputs:
        manifest = _manifest(connection, item.snapshot_id)
        if manifest is None:
            continue  # not a dated-rows cut
        problem = _problem(manifest, contract)
        if problem is not None:
            code, detail = problem
            raise AvailabilityRefused(code, f"stage {stage_key!r} input {item.name!r}: {detail}")


def _fold_snapshot_inputs(stages: tuple) -> list[tuple[str, Any]]:
    """``(stage key, input)`` of each snapshot input of a stage bound to a split lock (or a lock
    set), or of a stage that feeds one through any chain of stage inputs."""
    from .campaign_models import SnapshotSource, StageOutputSource, StageSource

    by_key = {stage.key: stage for stage in stages}
    stack = [stage.key for stage in stages if getattr(stage, "gate_evidence", None) is not None]
    reached: set[str] = set()
    while stack:
        key = stack.pop()
        if key in reached or key not in by_key:
            continue
        reached.add(key)
        for item in getattr(by_key[key], "inputs", None) or ():
            if isinstance(item, StageOutputSource | StageSource):
                stack.append(item.stage)
    return [
        (stage.key, item)
        for stage in stages
        if stage.key in reached
        for item in getattr(stage, "inputs", None) or ()
        if isinstance(item, SnapshotSource)
    ]


def _contract(connection: sqlite3.Connection, module_id: str) -> Mapping[str, Any] | None:
    """The contract the module's locked plan declares, or None. A plan the module's config names
    but that cannot be read is refused; a config that names no plan declares no contract."""
    from .research_module_state import get_state

    try:
        declared = _declared_policy(connection, module_id, gated=True)
    except AvailabilityRefused:
        config = (get_state(connection, module_id) or {}).get("config") or {}
        if config.get("experiment_ref") is None:
            return None
        raise
    return None if declared is None else declared.get("data_contract")


def _manifest(connection: sqlite3.Connection, snapshot_id: str) -> dict[str, Any] | None:
    """The snapshot's cut manifest, or None when it holds none; an unreadable one is refused."""
    from .cut_manifest_reader import CutManifestUnreadable, read_cut_manifest

    try:
        raw = read_cut_manifest(connection, snapshot_id)
        manifest = None if raw is None else json.loads(raw)
    except (CutManifestUnreadable, ValueError, RecursionError) as error:
        raise AvailabilityRefused(DATED_ROWS_INVALID, str(error)) from None
    if raw is not None and not isinstance(manifest, dict):
        raise AvailabilityRefused(
            DATED_ROWS_INVALID, f"snapshot {snapshot_id!r}: its cut manifest is not an object"
        )
    return manifest


def _problem(manifest: dict[str, Any], contract: Mapping[str, Any]) -> tuple[str, str] | None:
    mode = manifest.get("mode", "latest")  # a manifest without the key holds the latest view
    if mode != contract["cut_mode"]:
        return (
            CUT_MODE_NOT_PLANNED,
            f"the cut's mode is {mode!r}, not the plan's cut_mode {contract['cut_mode']!r}",
        )
    excluded = contract.get("excluded_fields") or {}
    connectors = _connectors(manifest)
    filters = manifest.get("fields")
    for connector, names in sorted(excluded.items()):
        if connectors is not None and connector not in connectors:
            continue
        carried = filters.get(connector) if isinstance(filters, dict) else None
        if not isinstance(carried, list):
            return (
                CUT_FIELDS_NOT_PLANNED,
                f"the cut states no field filter for {connector!r}, and the plan excludes "
                f"{', '.join(sorted(names))}",
            )
        planned_out = sorted(set(names).intersection(map(str, carried)))
        if planned_out:
            return (
                CUT_FIELDS_NOT_PLANNED,
                f"the cut carries {', '.join(planned_out)} of {connector!r}, which the plan "
                "excludes",
            )
    return None


def _connectors(manifest: dict[str, Any]) -> set[str] | None:
    """The connectors the cut names, or None when it does not say (any may have contributed)."""
    sources = manifest.get("sources")
    if not isinstance(sources, list) or not sources:
        return None
    named = [source.get("connector_id") if isinstance(source, dict) else None for source in sources]
    return set(named) if all(isinstance(name, str) for name in named) else None


__all__ = ["CUT_FIELDS_NOT_PLANNED", "CUT_MODE_NOT_PLANNED", "check_spec"]

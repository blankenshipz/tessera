"""Plan seals: the snapshots locked plan experiments pin as sealed inputs.

Every snapshot pinned as a sealed input by **any** locked version of an experiment, current
or superseded, is sealed on the instance. History counts so that re-locking a plan without
the pin cannot unseal it; the locked versions are the record, so there is no table.

Each extension namespace of a locked version is read through its owning module's optional
``plan_sealed_inputs(extension) -> list[{"name", "snapshot_id", "digest"}]`` hook. A namespace
no registered or installed module owns is skipped (the one residual: uninstalling a module
drops its seals). An owner without the hook refuses, since a locked version of its namespace
exists. An installed but broken module that owns the namespace, or whose module id cannot be
read, refuses instead of skipping.
A hook that raises or returns anything but that shape fails closed with
``plan_seal_unreadable``; so does stored content that cannot be read.
Domain-neutral: core never interprets a module's extension itself.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

PLAN_SEAL_UNREADABLE = "plan_seal_unreadable"

_SHA256 = re.compile(r"[0-9a-f]{64}")


class PlanSealRefused(ValueError):
    """The plan seals cannot be read; every caller must refuse (fail closed)."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class PlanSeal:
    module_id: str
    experiment_id: str
    snapshot_id: str
    digest: str


def _unreadable(detail: str) -> PlanSealRefused:
    return PlanSealRefused(PLAN_SEAL_UNREADABLE, detail)


def _sealed_items(module_id: str, experiment_id: str, value: Any) -> list[PlanSeal]:
    if not isinstance(value, list):
        raise _unreadable(f"module {module_id} returned a non-list for experiment {experiment_id}")
    seals = []
    for item in value:
        if not isinstance(item, dict):
            raise _unreadable(f"module {module_id} returned a non-object seal")
        name, snapshot_id, digest = item.get("name"), item.get("snapshot_id"), item.get("digest")
        if not isinstance(name, str) or not name:
            raise _unreadable(f"module {module_id} returned a seal without a name")
        if not isinstance(snapshot_id, str) or not snapshot_id:
            raise _unreadable(f"module {module_id} returned a seal without a snapshot_id")
        if not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
            raise _unreadable(f"module {module_id} returned a seal with a malformed digest")
        seals.append(PlanSeal(module_id, experiment_id, snapshot_id, digest))
    return seals


def _broken_owner_may_exist(namespace: str) -> bool:
    """True when an installed but broken entry owns the namespace, or carries no module id
    (so it might). A broken upgrade is not an owner decision; its seals must not drop."""
    from .research_modules import discover_all, module_namespace

    for item in discover_all():
        if item.get("broken") is None:
            continue
        manifest = item.get("manifest")
        module_id = getattr(manifest, "module_id", None)
        if not isinstance(module_id, str) or module_namespace(module_id) == namespace:
            return True
    return False


def plan_seals(connection: sqlite3.Connection) -> list[PlanSeal]:
    """Every seal pinned by every locked experiment version, in row order.

    Raises ``PlanSealRefused(plan_seal_unreadable)`` when any locked version's seals cannot
    be read. An instance without the experiment tables has no seals; any other database
    error fails closed too, never as an empty list."""
    from .research_experiments import _extension_model_for_namespace, _has_table

    if not _has_table(connection, "experiment_definition_versions"):
        return []
    try:
        rows = connection.execute(
            """SELECT experiment_id, content_json FROM experiment_definition_versions
            WHERE status='locked' ORDER BY experiment_id, version"""
        ).fetchall()
    except sqlite3.OperationalError as error:
        raise _unreadable("the locked experiment versions are unreadable") from error
    seals: list[PlanSeal] = []
    for experiment_id, content_json in rows:
        try:
            extensions = json.loads(content_json).get("extensions", {})
        except (TypeError, ValueError, AttributeError) as error:
            raise _unreadable(f"experiment {experiment_id} content is unreadable") from error
        if not isinstance(extensions, dict):
            raise _unreadable(f"experiment {experiment_id} extensions are unreadable")
        for namespace, extension in sorted(extensions.items()):
            try:
                owner = _extension_model_for_namespace(namespace)
            except Exception as error:
                raise _unreadable(f"the owner of namespace {namespace!r} is unreadable") from error
            if owner is None:
                if _broken_owner_may_exist(namespace):
                    raise _unreadable(
                        f"an installed module that may own namespace {namespace!r} is broken"
                    )
                continue
            module_id, target = owner
            hook = getattr(target, "plan_sealed_inputs", None)
            if not callable(hook):
                # A locked version of this namespace exists, so its pins must be readable: a
                # module version without the hook (a downgrade) refuses instead of unsealing.
                raise _unreadable(
                    f"module {module_id} owns a locked plan namespace but has no "
                    "plan_sealed_inputs hook"
                )
            try:
                value = hook(extension)
            except Exception as error:
                raise _unreadable(
                    f"module {module_id} could not read experiment {experiment_id}"
                ) from error
            seals.extend(_sealed_items(module_id, experiment_id, value))
    return seals


def plan_sealed_digests(connection: sqlite3.Connection) -> frozenset[str]:
    """The content digests every locked plan seals."""
    return frozenset(seal.digest for seal in plan_seals(connection))


def plan_sealed_snapshot_ids(connection: sqlite3.Connection) -> frozenset[str]:
    """The snapshot ids every locked plan seals."""
    return frozenset(seal.snapshot_id for seal in plan_seals(connection))

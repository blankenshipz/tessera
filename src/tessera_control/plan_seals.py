"""Plan seals: the snapshots locked plan experiments pin as sealed inputs.

Every snapshot pinned as a sealed input by **any** locked version of an experiment, current
or superseded, is sealed on the instance. History counts so that re-locking a plan without
the pin cannot unseal it; the locked versions are the record, so there is no table.

Each extension namespace of a locked version is read through its owning module's
``plan_sealed_inputs(extension) -> list[{"name", "snapshot_id", "digest"}]`` hook. A namespace
no registered or installed module owns is skipped (the one residual: uninstalling a module
drops its seals). An owner without the hook refuses, since a locked version of its namespace
exists. An installed but broken module that owns the namespace, or whose module id cannot be
read, refuses instead of skipping.
A hook that raises or returns anything but that shape fails closed with
``plan_seal_unreadable``; so does stored content that cannot be read.
Domain-neutral: core never interprets a module's extension itself.

Sealed windows by date (ADR 0345): ``plan_sealed_windows`` reads each module's optional
``plan_sealed_windows(extension) -> list[{"name", "connector_id", "start", "end"}]`` hook over
the same locked versions. A connector named there may not hand out rows dated in the window
through any cut or export (``sealed_windows``). It runs ``plan_seals`` first, so unreadable
byte seals make the windows unreadable too. ``candidate_sealed_windows`` reads one version's
content the same way before it is locked, so a lock never makes the windows unreadable. Given
the database, it also refuses a window that overlaps days already released on that connector
(``sealed_window_already_released``): exposed days cannot be sealed again. The lock decision
and its preview pass their own connection.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from typing import Any

PLAN_SEAL_UNREADABLE = "plan_seal_unreadable"
SEALED_WINDOW_ALREADY_RELEASED = "sealed_window_already_released"

_SHA256 = re.compile(r"[0-9a-f]{64}")


class PlanSealRefused(ValueError):
    """The plan seals cannot be read, or forbid what was asked; every caller must refuse."""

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


def _locked_extensions(
    connection: sqlite3.Connection,
) -> Iterator[tuple[str, str, Any, Any]]:
    """``(experiment_id, module_id, hook owner, extension)`` for every namespace of every
    locked experiment version, in row order. A namespace no registered or installed module
    owns is skipped unless a broken installed module may own it. Raises
    ``PlanSealRefused(plan_seal_unreadable)`` for anything it cannot read."""
    from .research_experiments import _extension_model_for_namespace, _has_table

    if not _has_table(connection, "experiment_definition_versions"):
        return
    try:
        rows = connection.execute(
            """SELECT experiment_id, content_json FROM experiment_definition_versions
            WHERE status='locked' ORDER BY experiment_id, version"""
        ).fetchall()
    except sqlite3.OperationalError as error:
        raise _unreadable("the locked experiment versions are unreadable") from error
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
            yield experiment_id, module_id, target, extension


def plan_seals(connection: sqlite3.Connection) -> list[PlanSeal]:
    """Every seal pinned by every locked experiment version, in row order.

    Raises ``PlanSealRefused(plan_seal_unreadable)`` when any locked version's seals cannot
    be read. An instance without the experiment tables has no seals; any other database
    error fails closed too, never as an empty list."""
    seals: list[PlanSeal] = []
    for experiment_id, module_id, target, extension in _locked_extensions(connection):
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


# -- sealed windows by date (ADR 0345) -----------------------------------------------------

_CONNECTOR_ID = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_WINDOW_KEYS = frozenset({"name", "connector_id", "start", "end"})


@dataclass(frozen=True)
class SealedWindow:
    """A connector whose rows dated ``start``..``end`` (inclusive UTC days) a locked plan
    seals: no cut or export that can meet those days leaves the data API."""

    module_id: str
    experiment_id: str
    name: str
    connector_id: str
    start: str
    end: str


def _day(value: Any) -> date | None:
    if not isinstance(value, str) or _DAY.fullmatch(value) is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _window_items(module_id: str, experiment_id: str, value: Any) -> list[SealedWindow]:
    if not isinstance(value, list):
        raise _unreadable(f"module {module_id} returned non-list windows for {experiment_id}")
    windows = []
    for item in value:
        if not isinstance(item, dict) or set(item) != _WINDOW_KEYS:
            raise _unreadable(f"module {module_id} returned a window of another shape")
        name, connector_id = item["name"], item["connector_id"]
        if not isinstance(name, str) or not name:
            raise _unreadable(f"module {module_id} returned a window without a name")
        if (
            not isinstance(connector_id, str)
            or len(connector_id) > 128
            or _CONNECTOR_ID.fullmatch(connector_id) is None
        ):
            raise _unreadable(f"module {module_id} returned a window with a malformed connector")
        start, end = _day(item["start"]), _day(item["end"])
        if start is None or end is None:
            raise _unreadable(f"module {module_id} returned a window that is not two UTC days")
        if start > end:
            raise _unreadable(f"module {module_id} returned a window that ends before it starts")
        windows.append(
            SealedWindow(module_id, experiment_id, name, connector_id, item["start"], item["end"])
        )
    return windows


def _hook_windows(module_id: str, experiment_id: str, target: Any, extension: Any) -> list:
    hook = getattr(target, "plan_sealed_windows", None)
    if hook is None:
        return []
    if not callable(hook):
        raise _unreadable(f"module {module_id} has a plan_sealed_windows that is not callable")
    try:
        value = hook(extension)
    except Exception as error:
        raise _unreadable(
            f"module {module_id} could not read the windows of experiment {experiment_id}"
        ) from error
    return _window_items(module_id, experiment_id, value)


def plan_sealed_windows(connection: sqlite3.Connection) -> list[SealedWindow]:
    """Every sealed window declared by every locked experiment version, current or superseded,
    in row order (ADR 0345). A re-lock without a window never unseals one.

    Tripwire first: the byte seals (``plan_seals``) must be readable, or the windows are
    unreadable too. So a module rolled back past ``connectors`` (whose strict plan model can
    no longer parse a locked version naming them) still refuses. Past the tripwire, a module
    without the ``plan_sealed_windows(extension)`` hook declares no window. A hook that raises
    or returns another shape fails closed with ``plan_seal_unreadable``."""
    plan_seals(connection)
    windows: list[SealedWindow] = []
    for experiment_id, module_id, target, extension in _locked_extensions(connection):
        windows.extend(_hook_windows(module_id, experiment_id, target, extension))
    return windows


def candidate_sealed_windows(
    experiment_id: str, content: Any, connection: sqlite3.Connection | None = None
) -> list[SealedWindow]:
    """The windows one experiment version would seal once LOCKED, read exactly as
    ``plan_sealed_windows`` will read them (ADR 0345 section 1). The lock decision calls it
    and refuses a version whose windows are unreadable, since locked versions are permanent
    and unreadable windows would refuse every cut and export on the instance. A namespace no
    registered or installed module owns contributes nothing, as in ``_locked_extensions``.
    Raises ``PlanSealRefused(plan_seal_unreadable)``.

    With ``connection`` (the lock decision and its preview pass their own), a window sharing a
    day with one released on the same connector, by any experiment, raises
    ``PlanSealRefused(sealed_window_already_released)``. Without it only the content is read."""
    from .research_experiments import _extension_model_for_namespace

    extensions = content.get("extensions", {}) if isinstance(content, dict) else None
    if not isinstance(extensions, dict):
        raise _unreadable(f"experiment {experiment_id} extensions are unreadable")
    windows: list[SealedWindow] = []
    for namespace, extension in sorted(extensions.items()):
        try:
            owner = _extension_model_for_namespace(namespace)
        except Exception as error:
            raise _unreadable(f"the owner of namespace {namespace!r} is unreadable") from error
        if owner is None:
            continue
        module_id, target = owner
        windows.extend(_hook_windows(module_id, experiment_id, target, extension))
    if connection is not None:
        _refuse_released(connection, windows)
    return windows


def _refuse_released(connection: sqlite3.Connection, windows: list[SealedWindow]) -> None:
    from .sealed_window_releases import released_windows

    released = released_windows(connection) if windows else []
    for window in windows:
        for done in released:
            if (
                done.connector_id == window.connector_id
                and done.start <= window.end
                and window.start <= done.end
            ):
                raise PlanSealRefused(
                    SEALED_WINDOW_ALREADY_RELEASED,
                    f"connector {window.connector_id} rows dated {done.start} to {done.end} "
                    f"were released after scoring, so {window.start} to {window.end} cannot "
                    "be sealed",
                )

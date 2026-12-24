"""Where the evidence comes from. A source only reads: it has no method that writes.

The operator publishes a record by copying its JSON file into
``<data_root>/materials-records/<kind>/``. The pins come from the locked plan that the enabled
module's config names, so a published file cannot choose the policy or cascade it is judged by.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from tessera_materials import MODULE_ID, MaterialsRefused

from tessera_control.store import Conflict

RECORDS_DIRECTORY = "materials-records"
# ``hazard-policies`` has no surface of its own: ``hazard-screens`` reads the pinned one.
KINDS = (
    "structures",
    "hull-claims",
    "hazard-policies",
    "hazard-screens",
    "holdout-splits",
    "cascade-runs",
    "lab-reconciliations",
)
MAX_RECORD_BYTES = 16 * 1024 * 1024

EVIDENCE_UNREADABLE = "materials_evidence_unreadable"
RECORD_NOT_REGULAR = "materials_evidence_not_a_regular_file"
RECORD_TOO_LARGE = "materials_evidence_too_large"


class MaterialsSurfaceRefused(MaterialsRefused, Conflict):
    """The whole read is refused. Core's routes answer it as a 409 with ``code``."""


@dataclass(frozen=True)
class Entry:
    """One published record: its bytes, or the code that says why there are none."""

    name: str
    content: bytes | None = None
    code: str | None = None


@dataclass(frozen=True)
class Pins:
    """What the locked plan pins. ``None`` means that nothing is pinned, never that any is fine."""

    hazard_policy_digest: str | None = None
    cascade_spec_digest: str | None = None


class EvidenceSource(Protocol):
    def entries(self, kind: str) -> Iterator[Entry]:
        """The records of one kind, in name order."""

    def pins(self) -> Pins: ...


class MemoryEvidence:
    """Records held in memory as ``{kind: [record, ...]}``, for tests and offline use."""

    def __init__(self, records: Mapping[str, Sequence[Any]], pins: Pins | None = None) -> None:
        unknown = sorted(set(records) - set(KINDS))
        if unknown:
            raise ValueError(f"unknown evidence kind {unknown[0]!r}")
        self._records, self._pins = records, pins or Pins()

    def entries(self, kind: str) -> Iterator[Entry]:
        for number, record in enumerate(self._records.get(kind, ())):
            yield Entry(f"{number:04d}.json", json.dumps(record).encode())

    def pins(self) -> Pins:
        return self._pins


class DirectoryEvidence:
    """Records published as ``<root>/<kind>/*.json``."""

    def __init__(self, root: str | Path, pins: Pins | None = None) -> None:
        self._root, self._pins = Path(root), pins or Pins()

    def entries(self, kind: str) -> Iterator[Entry]:
        folder = self._root / kind
        try:
            names = sorted(name for name in os.listdir(folder) if name.endswith(".json"))
        except FileNotFoundError:
            return
        except OSError:
            # Not the same as an empty folder: the reader must not take it for "no records".
            raise MaterialsSurfaceRefused(
                EVIDENCE_UNREADABLE, f"the published {kind} cannot be listed"
            ) from None
        for name in names:
            yield _read(folder / name)

    def pins(self) -> Pins:
        return self._pins


def _name(name: str) -> str:
    """A file name that JSON can carry: undecodable bytes are shown as escapes."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return name.encode("utf-8", "backslashreplace").decode("utf-8")
    return name


def _read(path: Path) -> Entry:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            # Checked before fdopen, which refuses a directory itself.
            regular = stat.S_ISREG(os.fstat(descriptor).st_mode)
            stream = os.fdopen(descriptor, "rb") if regular else None
        except BaseException:
            os.close(descriptor)
            raise
        if stream is None:
            os.close(descriptor)
            return Entry(_name(path.name), code=RECORD_NOT_REGULAR)
        with stream:
            content = stream.read(MAX_RECORD_BYTES + 1)
    except OSError:
        code = RECORD_NOT_REGULAR if path.is_symlink() else EVIDENCE_UNREADABLE
        return Entry(_name(path.name), code=code)
    if len(content) > MAX_RECORD_BYTES:
        return Entry(_name(path.name), code=RECORD_TOO_LARGE)
    return Entry(_name(path.name), content)


class InstanceEvidence:
    """The evidence of a running instance, through its public research-data store."""

    def __init__(self, store: Any) -> None:
        self._store = store

    def entries(self, kind: str) -> Iterator[Entry]:
        root = Path(self._store.data_config().data_root) / RECORDS_DIRECTORY
        return DirectoryEvidence(root).entries(kind)

    def pins(self) -> Pins:
        from tessera_control.trading_plugins import locked_plan_extension

        # A generic core reader despite its module's name: it takes the module id.
        plan = locked_plan_extension(self._store.database_path, MODULE_ID) or {}
        return Pins(
            hazard_policy_digest=(plan.get("hazard_screen") or {}).get("policy_digest"),
            cascade_spec_digest=(plan.get("cascade") or {}).get("spec_digest"),
        )

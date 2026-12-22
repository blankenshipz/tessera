"""``platform.artifacts``: dated research data placed through platform storage.

A built-in provider behind the ``tessera.storage_providers`` seam. The data API, the kit and
admission keep working on the local working copy exactly as with ``local``; this provider
adds a durable copy placed through ``StoragePublisher`` onto the bucket profile that
``storage-backends.json`` (§8.6) maps to each ``dated_*`` retention class:

* every object is a ``storage_object_refs`` row (opaque per-reference key, hashed tenant and
  project namespaces, sha256 and size), never a key derived from a connector or file name;
* **classification** comes from the licence label the connector *declares*
  (``Connector.licence_label``), never from whether the operator listed it. A connector
  declaring a licensed label (anything outside ``PUBLIC_LICENCE_LABELS``) must be listed in
  ``licensed_connectors`` with that same label, or every placement is refused
  (``licensed_connector_not_configured`` / ``licence_label_mismatch``); an unknown or broken
  connector is refused too. A licensed connector's raw blobs, journals and row log are all
  ``dated_licensed`` / ``licensed`` with the label; listing an unlicensed connector makes it
  licensed (an operator may only tighten). Every placement goes through the admission gate;
* **sync_connector** places raw blobs write-once, then the journals and the row log as
  **append-only segments**: each sync places only the bytes after the last placed segment,
  after checking every placed segment still hashes to the matching local byte range (a
  rewritten local log fails closed);
* **publish_cut** places each cut file as ``dated_cut`` (and refuses a changed file); a cut
  whose manifest names licensed sources is placed ``dated_licensed`` under the same rules;
* **read-through**: a missing local log, custody directory or cut is rebuilt from its
  references with hashed reads into a staging path, renamed into place only when every
  object verified.

The log format and its hash chain are untouched: segments are byte ranges of the same file.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, BinaryIO, ClassVar

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import license_labels
from .connector_kit import INGEST_JOURNAL, RAW_INDEX, RawCustody
from .dated_data_store import LocalDatedDataStorage
from .dated_rows import DatedRowLog
from .licensed_labels import is_licensed_label
from .project_artifacts import ProjectArtifactStorageError
from .storage_providers import StorageProviderManifest, StorageUnavailable
from .storage_refs import StorageRef, StorageRefError

PROVIDER_ID = "platform.artifacts"
JOURNALS = (INGEST_JOURNAL, RAW_INDEX)
_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA = re.compile(r"^[a-f0-9]{64}$")
_CHUNK = 1024 * 1024


class PlatformArtifactsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    project_id: str = Field(default="dated-data", pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    # connector id -> licence label. Required for every connector whose declared licence label
    # is licensed (the label must match); its raw blobs, journals and log are dated_licensed.
    licensed_connectors: dict[str, str] = Field(default_factory=dict)

    @field_validator("licensed_connectors")
    @classmethod
    def _labels(cls, value: dict[str, str]) -> dict[str, str]:
        for connector, label in value.items():
            LocalDatedDataStorage._connector(connector)
            if not license_labels.LABEL_RE.match(label) or label in license_labels.RESERVED:
                raise ValueError("licence labels are short lowercase identifiers")
        return value


class _Slice(io.RawIOBase):
    """``length`` bytes of ``path`` from ``offset``, read on demand."""

    def __init__(self, path: Path, offset: int, length: int):
        self._file = path.open("rb")
        self._file.seek(offset)
        self._left = length

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        count = min(len(buffer), self._left)
        if count <= 0:
            return 0
        data = self._file.read(count)
        buffer[: len(data)] = data
        self._left -= len(data)
        return len(data)

    def close(self) -> None:
        self._file.close()
        super().close()


def _range_sha(path: Path, offset: int, length: int) -> str:
    digest, source = hashlib.sha256(), _Slice(path, offset, length)
    try:
        while chunk := source.read(_CHUNK):
            digest.update(chunk)
    finally:
        source.close()
    return digest.hexdigest()


def declared_licence_label(connector_id: str) -> str:
    """The licence label the installed connector declares (``Connector.licence_label``).
    Raises ``StorageUnavailable`` when the connector is unknown or fails to load: its data
    cannot be classified, so it is never placed (fail closed)."""
    from .research_data_commands import available_connectors

    for cid, cls, _error in available_connectors():
        if cid == connector_id:
            label = getattr(cls, "licence_label", None) if cls is not None else None
            if not isinstance(label, str) or not license_labels.LABEL_RE.match(label):
                break
            return label
    raise StorageUnavailable(
        f"licensed_connector_unknown: connector {connector_id!r} cannot be loaded, so its "
        "licence cannot be classified; nothing was placed"
    )


class PlatformArtifactsStorage(LocalDatedDataStorage):
    provider_id = PROVIDER_ID

    def __init__(
        self,
        root: str | Path,
        publisher,
        settings: PlatformArtifactsSettings,
        *,
        licence_label_of=None,
    ):
        super().__init__(root)
        self.publisher = publisher
        self.settings = settings
        # connector id -> declared licence label (injectable for tests)
        self._licence_label_of = licence_label_of or declared_licence_label

    def __repr__(self) -> str:
        return f"PlatformArtifactsStorage(root={str(self.root)!r}, [placement redacted])"

    # -- naming (logical names only; object keys are opaque) ---------------------------------

    @staticmethod
    def _scope(cid: str) -> str:
        return f"dated:{cid}"

    @staticmethod
    def _cut_scope(cut_id: str) -> str:
        return f"cut:{cut_id}"

    def _find(self, scope: str, name: str | None = None) -> list[StorageRef]:
        return self.publisher.find(scope, name, project_id=self.settings.project_id)

    def _publish(self, path: Path, offset: int, length: int, sha: str, **fields) -> StorageRef:
        source = _Slice(path, offset, length)
        try:
            return self.publisher.publish(
                source, sha256=sha, size=length, project_id=self.settings.project_id, **fields
            )
        finally:
            source.close()

    # -- StorageReplication ------------------------------------------------------------------

    def _licensed_class(self, cid: str, declared: str) -> dict[str, Any]:
        """The placement class for data from connector ``cid`` declaring ``declared``."""
        configured = self.settings.licensed_connectors.get(cid)
        if configured is None:
            if is_licensed_label(declared):
                raise StorageUnavailable(
                    f"licensed_connector_not_configured: connector {cid!r} declares licence "
                    f"label {declared!r}; list it in licensed_connectors with that label (and "
                    "have the owner approve a licence policy) before its data is placed"
                )
            return {"retention_class": "dated_record", "data_class": "public"}
        if is_licensed_label(declared) and configured != declared:
            raise StorageUnavailable(
                f"licence_label_mismatch: connector {cid!r} declares {declared!r} but "
                f"licensed_connectors lists {configured!r}"
            )
        return {
            "retention_class": "dated_licensed",
            "data_class": "licensed",
            "licence_label": configured,
        }

    def _connector_class(self, cid: str) -> dict[str, Any]:
        return self._licensed_class(cid, self._licence_label_of(cid))

    def _place_segments(
        self, path: Path, scope: str, name: str, role: str, stats, placement: dict[str, Any]
    ) -> None:
        """Place the bytes of ``path`` after its last placed segment (append-only)."""
        if not path.exists():
            return
        size = path.stat().st_size
        end = 0
        for ref in self._find(scope, name):
            if ref.segment_offset != end:
                raise StorageUnavailable(f"{name} segments are not contiguous")
            if ref.segment_offset + ref.size > size:
                raise StorageUnavailable(f"{name} placed copy is ahead of the working copy")
            if _range_sha(path, ref.segment_offset, ref.size) != ref.sha256:
                raise StorageUnavailable(f"{name} working copy diverged from its placed copy")
            end += ref.size
        if size == end:
            return
        sha = _range_sha(path, end, size - end)
        self._publish(
            path,
            end,
            size - end,
            sha,
            object_role=role,
            logical_scope=scope,
            logical_name=name,
            segment_offset=end,
            **placement,
        )
        stats["objects_written"] += 1
        stats["bytes_written"] += size - end

    def sync_connector(self, connector_id: str) -> dict[str, Any]:
        """Blobs, then journals, then the log, so a placed journal or log segment never
        references bytes that were not placed first."""
        cid = self._connector(connector_id)
        scope = self._scope(cid)
        stats = {"objects_written": 0, "bytes_written": 0}
        directory = self.root / "custody" / cid
        # Classified once, before anything is placed: raw blobs, journals and the log all
        # carry the connector's class, so licensed bytes never land as public.
        placement = self._connector_class(cid)
        try:
            placed = {ref.logical_name for ref in self._find(scope)}
            for digest in _indexed_digests(directory / RAW_INDEX):
                name = f"raw/{digest}"
                if name in placed:
                    continue
                blob = directory / "raw" / digest[:2] / digest
                size = blob.stat().st_size
                if _range_sha(blob, 0, size) != digest:
                    raise StorageUnavailable("a local raw payload is corrupt")
                self._publish(
                    blob,
                    0,
                    size,
                    digest,
                    object_role="raw",
                    logical_scope=scope,
                    logical_name=name,
                    **placement,
                )
                stats["objects_written"] += 1
                stats["bytes_written"] += size
            for journal in JOURNALS:
                self._place_segments(
                    directory / journal,
                    scope,
                    f"journal/{journal}",
                    "journal_segment",
                    stats,
                    placement,
                )
            self._place_segments(
                self.root / "logs" / cid / "rows.jsonl",
                scope,
                "log/rows.jsonl",
                "log_segment",
                stats,
                placement,
            )
        except (StorageRefError, ProjectArtifactStorageError, OSError) as error:
            raise StorageUnavailable(
                _fixed(error), retryable=getattr(error, "retryable", False)
            ) from None
        return {"provider": PROVIDER_ID, **stats}

    def publish_cut(self, cut_id: str) -> dict[str, Any]:
        directory = super().cut_directory(cut_id)
        scope = self._cut_scope(cut_id)
        stats = {"objects_written": 0, "bytes_written": 0}
        try:
            placed = {ref.logical_name: ref for ref in self._find(scope)}
            files = [p for p in sorted(directory.iterdir()) if p.is_file() and _FILE.match(p.name)]
            if not files:
                raise StorageUnavailable("the cut directory is empty")
            placement = self._cut_class(directory)
            for path in files:
                size = path.stat().st_size
                sha = _range_sha(path, 0, size)
                if path.name in placed:
                    if placed[path.name].sha256 != sha:
                        raise StorageUnavailable("a placed cut file differs from the local one")
                    continue
                self._publish(
                    path,
                    0,
                    size,
                    sha,
                    object_role="cut_file",
                    logical_scope=scope,
                    logical_name=path.name,
                    **placement,
                )
                stats["objects_written"] += 1
                stats["bytes_written"] += size
        except (StorageRefError, ProjectArtifactStorageError, OSError) as error:
            raise StorageUnavailable(
                _fixed(error), retryable=getattr(error, "retryable", False)
            ) from None
        return {"provider": PROVIDER_ID, **stats}

    def _cut_class(self, directory: Path) -> dict[str, Any]:
        """``dated_cut`` unless the cut's manifest names a licensed source: then the one
        licensed label, under the same rules as the connector itself (a cut mixing two
        licences is refused: one reference carries one licence)."""
        from .dated_rows import CUT_MANIFEST

        manifest = directory / CUT_MANIFEST
        sources: list[Any] = []
        if manifest.exists():
            try:
                document = json.loads(manifest.read_bytes())
            except ValueError:
                raise StorageUnavailable("the cut manifest is not valid JSON") from None
            sources = document.get("sources") or [] if isinstance(document, dict) else []
            if not isinstance(sources, list):
                raise StorageUnavailable("the cut manifest's sources are malformed")
        licensed: dict[str, dict[str, Any]] = {}
        for source in sources:
            if not isinstance(source, dict) or not isinstance(source.get("connector_id"), str):
                raise StorageUnavailable("the cut manifest's sources are malformed")
            cid = source["connector_id"]
            declared = source.get("licence_label")
            if not isinstance(declared, str):
                raise StorageUnavailable("the cut manifest's sources are malformed")
            label = self._licence_label_of(cid) if not is_licensed_label(declared) else declared
            placement = self._licensed_class(cid, label)
            if placement["retention_class"] == "dated_licensed":
                licensed[placement["licence_label"]] = placement
        if len(licensed) > 1:
            raise StorageUnavailable(
                "cut_mixes_licences: a cut drawing on more than one licence is not placed"
            )
        if licensed:
            return next(iter(licensed.values()))
        return {"retention_class": "dated_cut", "data_class": "private_derived"}

    # -- DatedDataStorage (read-through) -----------------------------------------------------

    def log(self, connector_id: str) -> DatedRowLog:
        cid = self._connector(connector_id)
        path = self.root / "logs" / cid / "rows.jsonl"
        if not path.exists():
            refs = self._find(self._scope(cid), "log/rows.jsonl")
            if refs:
                self._hydrate_file(path, refs)
        return super().log(cid)

    def has_log(self, connector_id: str) -> bool:
        if super().has_log(connector_id):
            return True
        cid = self._connector(connector_id)
        return bool(self._find(self._scope(cid), "log/rows.jsonl"))

    def custody(self, connector_id: str) -> RawCustody:
        cid = self._connector(connector_id)
        directory = self.root / "custody" / cid
        if not directory.exists():
            refs = [
                r for r in self._find(self._scope(cid)) if not r.logical_name.startswith("log/")
            ]
            if refs:
                self._hydrate_directory(directory, refs, self._custody_path)
        return super().custody(cid)

    def cut_directory(self, cut_id: str) -> Path:
        directory = super().cut_directory(cut_id)
        if not directory.exists():
            refs = self._find(self._cut_scope(cut_id))
            if refs:
                self._hydrate_directory(directory, refs, self._cut_path)
        return directory

    @staticmethod
    def _custody_path(ref: StorageRef) -> tuple[str, ...]:
        if ref.logical_name.startswith("raw/"):
            digest = ref.logical_name[4:]
            if not _SHA.match(digest) or digest != ref.sha256:
                raise StorageUnavailable("a raw reference is malformed")
            return ("raw", digest[:2], digest)
        name = ref.logical_name.removeprefix("journal/")
        if name not in JOURNALS:
            raise StorageUnavailable("a custody reference is malformed")
        return (name,)

    @staticmethod
    def _cut_path(ref: StorageRef) -> tuple[str, ...]:
        if not _FILE.match(ref.logical_name):
            raise StorageUnavailable("a cut reference names an unsafe file")
        return (ref.logical_name,)

    def _read_into(self, ref: StorageRef, sink: BinaryIO) -> None:
        try:
            self.publisher.read_to(ref, sink)
        except (StorageRefError, ProjectArtifactStorageError) as error:
            raise StorageUnavailable(
                _fixed(error), retryable=getattr(error, "retryable", False)
            ) from None

    def _hydrate_file(self, path: Path, refs: list[StorageRef]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.pull-", dir=path.parent)
        try:
            with os.fdopen(handle, "wb") as sink:
                self._write_segments(refs, sink)
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def _write_segments(self, refs: list[StorageRef], sink: BinaryIO) -> None:
        end = 0
        for ref in sorted(refs, key=lambda r: r.segment_offset or 0):
            if (ref.segment_offset or 0) != end:
                raise StorageUnavailable("placed segments are not contiguous")
            self._read_into(ref, sink)
            end += ref.size

    def _hydrate_directory(self, directory: Path, refs: list[StorageRef], where) -> None:
        directory.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{directory.name}.pull-", dir=directory.parent))
        try:
            groups: dict[tuple[str, ...], list[StorageRef]] = {}
            for ref in refs:
                groups.setdefault(where(ref), []).append(ref)
            for parts, members in groups.items():
                target = staging.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("wb") as sink:
                    self._write_segments(members, sink)
            os.replace(staging, directory)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise


def _indexed_digests(path: Path) -> list[str]:
    if not path.exists():
        return []
    digests: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        digest = json.loads(line).get("sha256")
        if not isinstance(digest, str) or not _SHA.match(digest):
            raise StorageUnavailable("the raw index names an invalid sha256")
        if digest not in digests:
            digests.append(digest)
    return digests


def _fixed(error: Exception) -> str:
    """Typed codes and fixed provider text only (S3BackendError text is already fixed)."""
    return str(error)[:300]


class PlatformArtifactsStorageProvider:
    """Built in: a local working copy placed through platform storage references."""

    manifest: ClassVar[StorageProviderManifest] = StorageProviderManifest(
        provider_id=PROVIDER_ID,
        provider_version="1",
        summary=(
            "Local working copy plus platform-placed references (storage-backends.json "
            "bucket profiles, dated_* retention classes, licensed-input gate)."
        ),
        settings_model=PlatformArtifactsSettings,
        supports_object_lock=True,
        immutable_custody=True,
        capabilities=frozenset(
            {
                "local_working_copy",
                "remote_replica",
                "read_through_cache",
                "write_once_objects",
                "append_only_logs",
                "hashed_verify",
            }
        ),
    )

    @classmethod
    def open(
        cls,
        *,
        data_root: Path,
        settings: PlatformArtifactsSettings | None,
        secrets: Mapping[str, str],
        state_dir: Path | None = None,
        registry=None,
        admission=None,
        licence_label_of=None,
    ) -> PlatformArtifactsStorage:
        from .storage_backends import BackendRegistry, StorageBackendConfigError
        from .storage_publish import StoragePublisher

        if state_dir is None:
            raise StorageUnavailable("platform.artifacts needs the state directory")
        settings = settings or PlatformArtifactsSettings()
        try:
            registry = registry or BackendRegistry(Path(state_dir))
        except StorageBackendConfigError as error:
            raise StorageUnavailable(str(error)) from None
        if admission is None:
            from .licensed_admission import admission_gate

            admission = admission_gate(Path(state_dir))
        publisher = StoragePublisher(Path(state_dir), registry, admission=admission)
        return PlatformArtifactsStorage(
            data_root, publisher, settings, licence_label_of=licence_label_of
        )

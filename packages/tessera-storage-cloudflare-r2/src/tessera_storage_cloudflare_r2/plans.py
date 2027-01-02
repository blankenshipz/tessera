"""The control side of worker staging: issue a plan, accept the results, drop the rest.

The credentials stay here. A plan (``staging.py`` documents the file) holds presigned GET URLs for
exactly the objects a stored manifest lists, and presigned PUT URLs for result slots. Licensed
data needs the same opt-in and private-bucket check as storing it. Core's ``presign_ref`` still
refuses every licensed reference; this signs only this plugin's own objects.

**Who may hold a plan is the caller's decision.** Nothing here knows which provider a worker runs
on, and core's compute admission (``licensed_inputs``) does not see a plan: issue one for licensed
data only to compute the data's owner allows.

Download URLs live an hour at most. Upload URLs end with them unless ``output_expires`` gives them
up to a day, so that a job in a container that is gone when it ends can still publish.

A session's objects::

    <prefix>/v1/staging/<session>/session.json      what was issued; workers cannot write it
    <prefix>/v1/staging/<session>/out/<slot>        uploads, until accepted or discarded
    <prefix>/v1/staging/<session>/out/manifest.json

Workers are not trusted with the result: ``accept_outputs`` reads every upload back, compares its
sha256 and size with the worker's manifest and only then stores it as a fileset (``filesets.py``)
whose id is the session's, under the licence labels of the session's inputs. Uploads it refuses
are deleted.

An upload URL cannot limit the size of what is sent: ``max_output_bytes`` is checked when the
results are accepted. Until uploads are accepted, refused or discarded, the bucket holds them.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tessera_control.dated_rows import CUT_MANIFEST, CUT_VERSION_V2
from tessera_control.storage_provider_kit import LocalDatedDataStorage

from . import filesets, segments, staging
from .client import R2Client, R2StorageError
from .filesets import STAYS_LOCAL, FileEntry
from .licensed import Labels
from .segments import parse_json, put_once, sha256

if TYPE_CHECKING:
    from .storage import R2DatedDataStorage

SESSION_FORMAT = "tessera-r2-staging-session-v1"
DEFAULT_EXPIRES = 900  # seconds
DEFAULT_OUTPUT_BYTES = 1024**3
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
_SESSION = re.compile(r"stg_[0-9a-f]{32}")
_SHA = re.compile(r"[0-9a-f]{64}")
MAX_NOTE = 200
# What a URL, a reference to a credential or a key looks like. A help, not a guarantee. A UUID,
# as providers name workers, passes: its runs are short.
_SECRET_LIKE = re.compile(r"://|credential-ref|x-amz-|[a-z0-9+/_=]{32,}", re.IGNORECASE)


class OutputsRefused(R2StorageError):  # noqa: N818 - names the condition
    """What a worker published is not what it may publish or said it did; the uploads are
    dropped. Any other error (an outage, a full disk) leaves them for another try."""


@dataclass(frozen=True)
class _Object:
    key: str
    size: int
    sha256: str


@dataclass(frozen=True)
class _Source:
    """One dataset: its files (each the concatenation of some objects) and its licence."""

    kind: str
    id: str
    files: dict[str, tuple[_Object, ...]]
    labels: Labels
    connector_ids: tuple[str, ...]


# -- what a dataset consists of ------------------------------------------------------------------


def _cut(storage: R2DatedDataStorage, cut_id: str) -> _Source:
    LocalDatedDataStorage.cut_directory(storage, cut_id)  # refuses what is not a cut id
    index_key = storage.key("cuts", cut_id, "_index.json")
    found = storage.client.read(index_key)
    if found is None:
        raise R2StorageError("stage", cut_id, "the cut is not published")
    index = parse_json(found[0], "stage", index_key, "cut index")
    digests = storage._cut_index(index)
    files: dict[str, tuple[_Object, ...]] = {}
    for item in index["files"]:
        name, size = item["name"], item.get("size")
        if type(size) is not int or size < 0:
            raise R2StorageError("stage", index_key, "malformed cut index: a file size")
        key = storage.key("cuts", cut_id, name)
        files[f"cuts/{cut_id}/{name}"] = (_Object(key, size, digests[name]),)
    if CUT_MANIFEST not in digests:
        raise R2StorageError("stage", cut_id, STAYS_LOCAL)
    manifest_key = storage.key("cuts", cut_id, CUT_MANIFEST)
    content = storage.client.get(manifest_key, expected_sha256=digests[CUT_MANIFEST])
    manifest = parse_json(content, "stage", manifest_key, "cut manifest")
    labels = storage.placeable_cut_labels(manifest)
    if labels is None:
        raise R2StorageError("stage", cut_id, STAYS_LOCAL)
    sources = tuple(sorted({source["connector_id"] for source in manifest["sources"]}))
    if manifest.get("version") == CUT_VERSION_V2:
        for entry in filesets.parse_entries(manifest.get("segments"), "stage", manifest_key):
            # The licence check read ``sources``; a segment of another connector escaped it.
            if entry.path.split("/")[:2] not in [["segments", cid] for cid in sources]:
                raise R2StorageError("stage", manifest_key, "malformed cut manifest: a segment")
            key = storage.key("segments", entry.sha256[:2], entry.sha256)
            files[f"cuts/{cut_id}/{entry.path}"] = (_Object(key, entry.size, entry.sha256),)
    return _Source("cut", cut_id, files, labels, sources)


def _connector(storage: R2DatedDataStorage, connector_id: str) -> _Source:
    cid = storage._connector(connector_id)
    labels = storage.placeable_labels(cid)
    if labels is None:
        raise R2StorageError("stage", cid, STAYS_LOCAL)
    grown = {f"logs/{cid}/rows.jsonl": storage.key("logs", cid, "rows.jsonl")}
    for name in storage.journals:
        grown[f"custody/{cid}/{name}"] = storage.key("custody", cid, name)
    files: dict[str, tuple[_Object, ...]] = {}
    for path, key in grown.items():
        remote = segments.find(storage.client, key)
        if remote is not None:
            files[path] = tuple(_Object(s.key(key), s.size, s.sha256) for s in remote.segments)
    if not files:
        raise R2StorageError("stage", cid, "nothing of the connector is stored")
    index_key = storage.key("custody", cid, storage.raw_index)
    for line in (segments.read(storage.client, index_key) or b"").splitlines():
        entry = parse_json(line, "stage", index_key, "raw index")
        digest, size = entry.get("sha256"), entry.get("size")
        if not isinstance(digest, str) or not _SHA.fullmatch(digest):
            raise R2StorageError("stage", index_key, "malformed raw index: a sha256")
        if type(size) is not int or size < 0:
            raise R2StorageError("stage", index_key, "malformed raw index: a size")
        relative = f"custody/{cid}/raw/{digest[:2]}/{digest}"
        files[relative] = (_Object(storage.key(*relative.split("/")), size, digest),)
    return _Source("connector", cid, files, labels, (cid,))


def _fileset(storage: R2DatedDataStorage, fileset_id: str) -> _Source:
    found = filesets.read_fileset(storage, fileset_id)
    labels = filesets.current_labels(storage, found.connector_ids, found.licence_labels)
    files = {
        entry.path: (
            _Object(
                filesets.file_key(storage, found.owner, entry.sha256), entry.size, entry.sha256
            ),
        )
        for entry in found.files
    }
    return _Source("fileset", fileset_id, files, labels, found.connector_ids)


def _select(source: _Source, only: Iterable[str] | None) -> dict[str, tuple[_Object, ...]]:
    """The files named by ``only``: exact paths, or directories ending in ``/``. One that
    matches nothing is an error. A cut's manifest always comes along."""
    if only is None:
        return source.files
    wanted = list(only)
    chosen: set[str] = set()
    for name in wanted:
        folder = isinstance(name, str) and name.endswith("/")
        hits = {p for p in source.files if (p.startswith(name) if folder else p == name)}
        if not hits:
            raise R2StorageError("stage", source.id, "a selected path is not in the dataset")
        chosen |= hits
    if not chosen:
        raise R2StorageError("stage", source.id, "nothing is selected")
    if source.kind == "cut":
        chosen.add(f"cuts/{source.id}/{CUT_MANIFEST}")
    return {path: objects for path, objects in source.files.items() if path in chosen}


# -- issuing -------------------------------------------------------------------------------------


def issue_plan(
    storage: R2DatedDataStorage,
    *,
    issued_for: str,
    issued_by: str | None = None,
    cut_id: str | None = None,
    connector_id: str | None = None,
    fileset_id: str | None = None,
    only: Iterable[str] | None = None,
    expires: int = DEFAULT_EXPIRES,
    output_expires: int | None = None,
    max_outputs: int = 0,
    max_output_bytes: int = DEFAULT_OUTPUT_BYTES,
    now: Callable[[], float] = time.time,
) -> staging.Plan:
    """A plan for one dataset: a published cut, a synced connector, or a fileset.

    ``issued_for`` says who or what it is for: the worker and its provider, or a note on custody.
    It and the optional ``issued_by`` stay in the session's record and are not in the plan.
    ``only`` selects files. ``max_outputs`` above 0 adds upload URLs for that many result files
    of ``max_output_bytes`` together. Every URL expires after ``expires`` seconds, but for the
    upload URLs when ``output_expires`` gives them longer, up to a day."""
    _check_note("issued_for", issued_for)
    if issued_by is not None:
        _check_note("issued_by", issued_by)
    given = [
        (read, value)
        for read, value in ((_cut, cut_id), (_connector, connector_id), (_fileset, fileset_id))
        if value is not None
    ]
    if len(given) != 1:
        raise ValueError("give exactly one of cut_id, connector_id and fileset_id")
    _check_expires(expires)
    if type(max_outputs) is not int or not 0 <= max_outputs <= staging.MAX_OUTPUT_FILES:
        raise ValueError(f"max_outputs must be 0 to {staging.MAX_OUTPUT_FILES}")
    if type(max_output_bytes) is not int or max_output_bytes < 1:
        raise ValueError("max_output_bytes must be at least 1")
    _check_output_expires(output_expires, expires)
    if output_expires is not None and max_outputs == 0:
        raise ValueError("output_expires needs max_outputs: the plan has no upload URLs")
    read, value = given[0]
    source = read(storage, value)
    files = _select(source, only)
    described = [
        {
            "path": path,
            "parts": [{"sha256": part.sha256, "size": part.size} for part in objects],
            "size": sum(part.size for part in objects),
        }
        for path, objects in sorted(files.items())
    ]
    session = "stg_" + secrets.token_hex(16)
    issued = now()
    record = {
        "connector_ids": list(source.connector_ids),
        "dataset": {"kind": source.kind, "id": source.id},
        "dataset_sha256": sha256(json.dumps(described, sort_keys=True).encode()),
        "files": described,
        "format": SESSION_FORMAT,
        "issued_at": staging.format_time(issued),
        "issued_by": issued_by,
        "issued_for": issued_for,
        "licence_labels": list(source.labels),
        "max_output_bytes": max_output_bytes,
        "max_outputs": max_outputs,
        "session": session,
    }
    if output_expires is not None:
        record["outputs_expire_at"] = staging.format_time(issued + output_expires)
    # Before any URL exists: the bucket is checked, and the issue is on record.
    client = storage.writer(source.labels)
    body = json.dumps(record, sort_keys=True).encode()
    put_once(client, _key(storage, session, "session.json"), body, _stats())
    planned = [
        {
            "path": path,
            "size": sum(part.size for part in objects),
            "parts": [
                {
                    "url": storage.client.presigned("GET", part.key, expires=expires),
                    "size": part.size,
                    "sha256": part.sha256,
                }
                for part in objects
            ],
        }
        for path, objects in sorted(files.items())
    ]
    return _plan(storage, record, planned, expires, output_expires, issued)


def renew_outputs(
    storage: R2DatedDataStorage,
    session: str,
    *,
    expires: int = DEFAULT_EXPIRES,
    output_expires: int | None = None,
    now: Callable[[], float] = time.time,
) -> staging.Plan:
    """Fresh upload URLs, and no downloads, for a session whose job outlived its plan. A part of
    an earlier upload is dropped first; a finished one is refused: accept or discard it.

    They expire after ``expires`` seconds, or after ``output_expires`` as in ``issue_plan``."""
    _check_expires(expires)
    _check_output_expires(output_expires, expires)
    record = _record(storage, session)
    if record["max_outputs"] == 0:
        raise R2StorageError("stage", session, "the session was issued without outputs")
    if storage.client.head(filesets.manifest_key(storage, session)) is not None:
        raise R2StorageError("stage", session, "the outputs were accepted already")
    if storage.client.head(_key(storage, session, "out", "manifest.json")) is not None:
        raise R2StorageError("stage", session, "the outputs are complete: accept or discard them")
    labels = _session_labels(storage, record)
    storage.require_private(labels)
    discard_outputs(storage, session)
    labelled = {**record, "licence_labels": list(labels)}
    return _plan(storage, labelled, [], expires, output_expires, now())


def _check_note(name: str, text: str) -> None:
    """Never repeats the text: it may be the secret it must not be."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_NOTE:
        raise ValueError(f"{name} must be a text of 1 to {MAX_NOTE} characters")
    if not text.isprintable():
        raise ValueError(f"{name} must be one line of printable characters")
    if _SECRET_LIKE.search(text):
        raise ValueError(f"{name} looks like it holds a URL or a secret; name the worker instead")


def _check_expires(expires: int) -> None:
    if type(expires) is not int or not staging.MIN_EXPIRES <= expires <= staging.MAX_EXPIRES:
        raise ValueError("expires must be 60 to 3600 seconds")


def _check_output_expires(output_expires: int | None, expires: int) -> None:
    """Never shorter than the downloads: results come after them."""
    if output_expires is None:
        return
    longest = staging.MAX_OUTPUT_EXPIRES
    if type(output_expires) is not int or not expires <= output_expires <= longest:
        raise ValueError(f"output_expires must be from expires ({expires}) to {longest} seconds")


def _stats() -> dict[str, int]:
    return {"objects_written": 0, "bytes_written": 0}


def _key(storage: R2DatedDataStorage, session: str, *parts: str) -> str:
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise ValueError("a session id is stg_ and 32 hex digits")
    return storage.key("staging", session, *parts)


def _plan(
    storage: R2DatedDataStorage,
    record: dict[str, Any],
    files: list[dict[str, Any]],
    expires: int,
    output_expires: int | None,
    issued: float,
) -> staging.Plan:
    session, outputs = record["session"], None
    upload_expires = expires if output_expires is None else output_expires
    if record["max_outputs"]:

        def slot(name: str) -> str:
            # The condition is signed: the holder can create the object, never replace one.
            return storage.client.presigned(
                "PUT",
                _key(storage, session, "out", name),
                expires=upload_expires,
                headers={"if-none-match": "*"},
            )

        outputs = {
            "urls": [slot(f"{number:04d}") for number in range(record["max_outputs"])],
            "manifest_url": slot("manifest.json"),
            "max_bytes": record["max_output_bytes"],
        }
        if upload_expires > expires:  # a worker with an older staging.py refuses this key
            outputs["expires_at"] = staging.format_time(issued + upload_expires)
    return staging.parse_plan(
        {
            "format": staging.PLAN_FORMAT,
            "session": session,
            "issued_at": staging.format_time(issued),
            "expires_at": staging.format_time(issued + expires),
            "dataset": record["dataset"],
            "dataset_sha256": record["dataset_sha256"],
            "licence_labels": record["licence_labels"],
            "files": files,
            "outputs": outputs,
        }
    )


# -- accepting -----------------------------------------------------------------------------------


def _record(storage: R2DatedDataStorage, session: str) -> dict[str, Any]:
    key = _key(storage, session, "session.json")
    record = parse_json(storage.client.get(key), "stage", key, "session record")
    if record.get("format") != SESSION_FORMAT or record.get("session") != session:
        raise R2StorageError("stage", key, "malformed session record")
    return record


def _session_labels(storage: R2DatedDataStorage, record: dict[str, Any]) -> Labels:
    """A result carries the licence of what it was made from, as labelled then and now."""
    return filesets.current_labels(
        storage, tuple(record["connector_ids"]), tuple(record["licence_labels"])
    )


def accept_outputs(storage: R2DatedDataStorage, session: str) -> dict[str, Any]:
    """Check a session's uploads and store them as the fileset ``session``.

    A wrong digest or size, a missing upload or a malformed manifest refuses all of them: the
    fileset's manifest is written last, and the uploads are deleted (``OutputsRefused``). Results
    that are not published yet, and failures of the store or this host, delete nothing.
    Accepting again returns the same fileset."""
    try:
        return _accept(storage, session)
    except OutputsRefused as refused:
        try:
            discard_outputs(storage, session)
            what = "the session's uploads were deleted"
        except R2StorageError:
            what = "the session's uploads could not be deleted: discard them"
        raise OutputsRefused(refused.op, refused.key, f"{refused.why}; {what}") from None


def _accept(storage: R2DatedDataStorage, session: str) -> dict[str, Any]:
    record = _record(storage, session)
    labels = _session_labels(storage, record)
    client = storage.writer(labels)
    if client.head(filesets.manifest_key(storage, session)) is not None:
        accepted = filesets.read_fileset(storage, session)
        stats = {**_stats(), "uploads_removed": discard_outputs(storage, session)}
        return _accepted(storage, session, accepted.files, labels, stats)
    storage.root.mkdir(parents=True, exist_ok=True)
    stats = _stats()
    with tempfile.TemporaryDirectory(prefix=".staging-accept-", dir=storage.root) as name:
        scratch = Path(name) / "upload"
        slots = _uploaded(storage, record, scratch)
        for slot, entry in slots:
            if shutil.disk_usage(storage.root).free < entry.size + staging.DEFAULT_RESERVE:
                raise R2StorageError("accept", session, "no room on this host to check an output")
            key = _key(storage, session, "out", f"{slot:04d}")
            _refuse_larger(client, key, entry.size)
            got = client.download(key, scratch, max_bytes=entry.size)
            if got != (entry.sha256, entry.size):
                why = "an output is missing" if got is None else "an output's sha256 is wrong"
                raise OutputsRefused("accept", key, why)
            stored = filesets.file_key(storage, session, entry.sha256)
            filesets.put_file_once(client, stored, scratch, entry, stats)
            scratch.unlink()
    files = tuple(entry for _, entry in slots)
    filesets.write_manifest(
        storage,
        client,
        kind=filesets.OUTPUTS,
        owner=session,
        connector_ids=tuple(record["connector_ids"]),
        labels=labels,
        files=files,
        source={"dataset": record["dataset"], "dataset_sha256": record["dataset_sha256"]},
        fileset_id=session,
    )
    return _accepted(
        storage,
        session,
        files,
        labels,
        {**stats, "uploads_removed": discard_outputs(storage, session)},
    )


def _accepted(
    storage: R2DatedDataStorage,
    session: str,
    files: tuple[FileEntry, ...],
    labels: Labels,
    stats: dict[str, int],
) -> dict[str, Any]:
    return {
        "provider": storage.provider_id,
        "fileset_id": session,
        "files": [entry.to_json() for entry in files],
        "licence_labels": list(labels),
        **stats,
    }


def _refuse_larger(client: R2Client, key: str, limit: int) -> None:
    """Before a download: an upload may be of any size."""
    info = client.head(key)
    if info is not None and info.size > limit:
        raise OutputsRefused("accept", key, "the object is larger than allowed")


def _uploaded(
    storage: R2DatedDataStorage, record: dict[str, Any], scratch: Path
) -> list[tuple[int, FileEntry]]:
    """The slots and files of the worker's manifest, within what the session allowed."""
    session = record["session"]
    key = _key(storage, session, "out", "manifest.json")
    _refuse_larger(storage.client, key, MAX_MANIFEST_BYTES)
    if storage.client.download(key, scratch, max_bytes=MAX_MANIFEST_BYTES) is None:
        raise R2StorageError("accept", key, "the worker has not published its outputs")
    content = scratch.read_bytes()
    scratch.unlink()
    try:
        document = parse_json(content, "accept", key, "output manifest")
        entries = filesets.parse_entries(document.get("files"), "accept", key)
    except R2StorageError as error:
        raise OutputsRefused("accept", key, error.why) from None
    expected = (staging.OUTPUTS_FORMAT, session, record["dataset_sha256"])
    if tuple(document.get(name) for name in ("format", "session", "dataset_sha256")) != expected:
        raise OutputsRefused("accept", key, "the output manifest is of another session")
    slots = [item.get("slot") for item in document["files"]]
    if slots != list(range(len(entries))) or len(entries) > record["max_outputs"]:
        raise OutputsRefused("accept", key, "malformed output manifest: a slot")
    if sum(entry.size for entry in entries) > record["max_output_bytes"]:
        raise OutputsRefused("accept", key, "the outputs are larger than the session allows")
    return list(zip(slots, entries, strict=True))


def discard_outputs(storage: R2DatedDataStorage, session: str) -> int:
    """Delete a session's uploads (only keys under its own ``out/``); how many there were. The
    accepted copies and the session record stay. While the plan's URLs live, its holder can upload
    again, so clear an abandoned session after they expired."""
    keys = [key for key, _ in storage.client.list_objects(_key(storage, session, "out") + "/")]
    return sum(storage.client.delete(key) for key in keys)

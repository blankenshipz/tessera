"""Adopting executed segmented cuts: check that they belong together and merge their manifests.

An adoption takes 1 to 8 executed segmented (``tessera-dated-rows-v2``) cuts and makes one
snapshot of them. ``merge_cut_manifests`` is the pure half: it turns the members' manifest bytes
into the manifest of the merged cut, or raises ``CutAdoptionRefused``. It reads no segment and no
database, so a merged manifest is still only a claim.

``adopt_cuts`` is the storage half. Adoption is where rows leave the data API, so it repeats the
sealed-window check for every member connector (ADR 0345), proves the merged manifest from the
segments' bytes and then writes the snapshot inside the caller's transaction. Segment bytes stay
in the segment store: the snapshot holds the manifest's bytes and, for each segment, chunk
metadata and one ``snapshot_external_files`` row. Verification reads every segment, so a caller
with large cuts runs ``prepare_adoption`` first, without a write transaction, and passes its
result to ``adopt_cuts``, which repeats every check but that one.

Adopting the same cuts into the same project again returns the snapshot that already holds them.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from . import sealed_windows, snapshot_external_files
from .approval_trust import decision_provenance
from .availability import DATED_ROWS_INVALID, snapshot_available_at
from .cut_manifest_reader import MAX_CUT_MANIFEST_BYTES
from .data_class import (
    parse_declaration,
    record_snapshot_data_class,
    refuse_relabelled_files,
    snapshot_data_class,
)
from .dated_rows import CUT_MANIFEST, CUT_VERSION_V2, DatedRowError, _canonical, parse_utc
from .dated_rows_segments import (
    LICENCE_VERIFICATION,
    PARTITION,
    VERIFIER_VERSION,
    CutVerification,
    _checked_manifest,
    _later,
    _place,
    record_verification,
    segments_root,
    verify_segmented_cut,
)
from .segment_store import SegmentStore
from .snapshot_chunks import (
    check_chunk_metadata,
    enforce_project_chunk_cap,
    insert_chunked_snapshot_rows,
    insert_chunks,
    validate_chunked_manifest,
)
from .store import Conflict, utc_now
from .workspace import InventoryEntry, WorkspaceInventory, inventory_digest

if TYPE_CHECKING:
    from .research_data_commands import ResearchDataStore

MAX_MEMBER_CUTS = 8

CUT_BUNDLE_SIZE_INVALID = "cut_bundle_size_invalid"
CUT_BUNDLE_REQUEST_REPEATED = "cut_bundle_request_repeated"
CUT_BUNDLE_SHAPE_MISMATCH = "cut_bundle_shape_mismatch"
CUT_BUNDLE_CONNECTOR_REPEATED = "cut_bundle_connector_repeated"
CUT_BUNDLE_SEGMENT_CONFLICT = "cut_bundle_segment_conflict"
CUT_BUNDLE_MANIFEST_TOO_LARGE = "cut_bundle_manifest_too_large"
CUT_MEMBER_NOT_SEGMENTED = "cut_member_not_segmented"
CUT_MEMBER_INVALID = "cut_member_invalid"
CUT_NOT_READY = "cut_not_ready"
CUT_FILES_MISSING = "cut_files_missing"
CUT_FILES_CHANGED = "cut_files_changed"
CUT_VERIFICATION_MISMATCH = "cut_verification_mismatch"
CUT_BUNDLE_ALREADY_ADOPTED = "cut_bundle_already_adopted"

INVENTORY_ROOT = "adopted-cuts"

# What every member must state identically; the merged manifest states it once.
SHAPE_KEYS = ("kind", "mode", "as_of", "recorded_by", "event_bound", "event_floor")


class CutAdoptionRefused(Conflict, ValueError):  # noqa: N818 - matches Conflict naming
    """The cuts cannot be adopted together. ``code`` is stable; ``detail`` names the member."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class MemberCut:
    """One executed segmented cut: its data request and the exact bytes of its manifest."""

    request_id: str
    manifest_bytes: bytes = field(repr=False)


@dataclass(frozen=True)
class MergedCut:
    """The merged cut's manifest. Neither field depends on the order the members came in."""

    request_ids: tuple[str, ...]  # sorted
    manifest_bytes: bytes = field(repr=False)


def merge_cut_manifests(members: Iterable[MemberCut]) -> MergedCut:
    """One v2 manifest for ``members``, or ``CutAdoptionRefused``.

    Totals are recomputed from the listed segments, and each member must already state the
    totals its own segments give, so a merge never repairs a wrong manifest. Merging one member
    gives that member's bytes."""
    members = list(members)
    _check_count(len(members))
    request_ids = sorted(member.request_id for member in members)
    for before, after in zip(request_ids, request_ids[1:], strict=False):
        if before == after:
            raise CutAdoptionRefused(
                CUT_BUNDLE_REQUEST_REPEATED, f"request {after!r} is listed more than once"
            )
    # The shape is compared before each manifest is checked in full, so a member of another kind
    # is refused as a mismatch.
    manifests = [_segmented(member) for member in members]
    _check_shape(members, manifests)
    for member, manifest in zip(members, manifests, strict=True):
        _check_member(member, manifest)
    _check_segments_agree(members, manifests)
    _check_connectors_differ(members, manifests)

    content = _encoded(_merged(manifests))
    if len(content) > MAX_CUT_MANIFEST_BYTES:
        raise CutAdoptionRefused(
            CUT_BUNDLE_MANIFEST_TOO_LARGE, "the merged manifest is over 4 MiB; adopt fewer cuts"
        )
    return MergedCut(tuple(request_ids), content)


def _encoded(manifest: Mapping[str, Any]) -> bytes:
    """The bytes ``write_segmented_cut`` gives a manifest."""
    return (_canonical(manifest) + "\n").encode("utf-8")


# -- checks ----------------------------------------------------------------------------------


def _check_count(count: int) -> None:
    if not 1 <= count <= MAX_MEMBER_CUTS:
        raise CutAdoptionRefused(
            CUT_BUNDLE_SIZE_INVALID, f"an adoption takes 1 to {MAX_MEMBER_CUTS} cuts, not {count}"
        )


def _segmented(member: MemberCut) -> dict[str, Any]:
    try:
        manifest = json.loads(member.manifest_bytes)
    except (TypeError, ValueError, RecursionError):
        raise CutAdoptionRefused(
            CUT_MEMBER_INVALID, f"request {member.request_id!r}: the cut manifest is not JSON"
        ) from None
    if not isinstance(manifest, dict) or manifest.get("version") != CUT_VERSION_V2:
        raise CutAdoptionRefused(
            CUT_MEMBER_NOT_SEGMENTED,
            f"request {member.request_id!r}: only a segmented ({CUT_VERSION_V2}) cut is adopted",
        )
    return manifest


def _check_shape(members: Sequence[MemberCut], manifests: Sequence[dict[str, Any]]) -> None:
    first = manifests[0]
    for member, manifest in zip(members[1:], manifests[1:], strict=True):
        differing = [
            key
            for key in SHAPE_KEYS
            if (key in manifest) != (key in first)
            or _canonical(manifest.get(key)) != _canonical(first.get(key))
        ]
        if differing:
            raise CutAdoptionRefused(
                CUT_BUNDLE_SHAPE_MISMATCH,
                f"requests {members[0].request_id!r} and {member.request_id!r} "
                f"differ in {', '.join(differing)}",
            )


def _check_member(member: MemberCut, manifest: dict[str, Any]) -> None:
    """The manifest is well formed, in canonical bytes, and states what its segments add up to."""
    try:
        _checked_manifest(member.manifest_bytes)
        # Also refuses a repeated JSON key, whose first value no reader would see.
        if _encoded(manifest) != member.manifest_bytes:
            raise DatedRowError("the cut manifest is not in canonical form")
        for name, value in _totals(manifest["segments"]).items():
            if _canonical(manifest[name]) != _canonical(value):
                raise DatedRowError(f"the manifest's {name} does not match its segments")
    except DatedRowError as failure:
        raise CutAdoptionRefused(
            CUT_MEMBER_INVALID, f"request {member.request_id!r}: {failure}"
        ) from None


def _check_segments_agree(
    members: Sequence[MemberCut], manifests: Sequence[dict[str, Any]]
) -> None:
    """A path names one file: two members that list it must list the same bytes."""
    listed: dict[str, tuple[str, int, str]] = {}
    for member, manifest in zip(members, manifests, strict=True):
        for entry in manifest["segments"]:
            sha256, size, request_id = listed.setdefault(
                entry["path"], (entry["sha256"], entry["size"], member.request_id)
            )
            if (sha256, size) != (entry["sha256"], entry["size"]):
                raise CutAdoptionRefused(
                    CUT_BUNDLE_SEGMENT_CONFLICT,
                    f"requests {request_id!r} and {member.request_id!r} list different bytes "
                    f"for {entry['path']}",
                )


def _check_connectors_differ(
    members: Sequence[MemberCut], manifests: Sequence[dict[str, Any]]
) -> None:
    """A merged manifest has one log head and one field list per connector."""
    owners: dict[str, str] = {}
    for member, manifest in zip(members, manifests, strict=True):
        for source in manifest["sources"]:
            connector_id = source["connector_id"]
            if connector_id in owners:
                raise CutAdoptionRefused(
                    CUT_BUNDLE_CONNECTOR_REPEATED,
                    f"requests {owners[connector_id]!r} and {member.request_id!r} are both "
                    f"cuts of {connector_id!r}",
                )
            owners[connector_id] = member.request_id


# -- the merged manifest -----------------------------------------------------------------------


def _merged(manifests: Sequence[dict[str, Any]]) -> dict[str, Any]:
    # By connector, partition (month) and part: the one order the v2 format admits.
    segments = sorted(
        (entry for manifest in manifests for entry in manifest["segments"]),
        key=lambda entry: _place(entry["path"]),
    )
    return {
        "version": CUT_VERSION_V2,
        **{key: manifests[0][key] for key in SHAPE_KEYS},
        "partition": PARTITION,
        # Only an upper bound on a segment holding several keys, so the largest covers them all.
        "segment_max_bytes": max(manifest["segment_max_bytes"] for manifest in manifests),
        "log_heads": _by_connector(manifests, "log_heads"),
        "sources": sorted(
            (source for manifest in manifests for source in manifest["sources"]),
            key=lambda source: source["connector_id"],
        ),
        "fields": _by_connector(manifests, "fields"),
        **_totals(segments),
        "segments": segments,
        "segments_root": segments_root(segments),
        "licence_verification": LICENCE_VERIFICATION,
    }


def _by_connector(manifests: Sequence[dict[str, Any]], name: str) -> dict[str, Any]:
    return {key: value for manifest in manifests for key, value in manifest[name].items()}


def _totals(segments: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The manifest claims that follow from its segment entries, taken in listed order."""
    through: str | None = None
    by_connector: dict[str, list[Mapping[str, Any]]] = {}
    for entry in segments:
        parse_utc(entry["known_through"], name="known_through")
        through = _later(through, entry["known_through"])
        by_connector.setdefault(_place(entry["path"])[0], []).append(entry)
    coverage = _coverage(segments)
    coverage["by_source"] = {name: _coverage(group) for name, group in by_connector.items()}
    return {
        "row_count": coverage["rows"],
        "known_through": through,
        "row_date_coverage": coverage,
    }


def _coverage(segments: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    first: str | None = None
    last: str | None = None
    for entry in segments:
        start, end = entry["event_first"], entry["event_last"]
        begins, ends = parse_utc(start, name="event_first"), parse_utc(end, name="event_last")
        # Of equal instants the first text is ``first`` and the last text ``last``, as the
        # verifier has it.
        if first is None or begins < parse_utc(first):
            first = start
        if last is None or ends >= parse_utc(last):
            last = end
    return {"first": first, "last": last, "rows": sum(entry["rows"] for entry in segments)}


# -- storage -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class PreparedAdoption:
    """Cuts that passed every check, with what reading their segments proved."""

    merged: MergedCut
    verification: CutVerification


def prepare_adoption(
    connection: sqlite3.Connection, store: ResearchDataStore, request_ids: Sequence[str]
) -> PreparedAdoption:
    """Check and verify the cuts without writing. Needs no transaction and authorizes nobody:
    ``adopt_cuts`` does that, and checks again whatever can have changed since."""
    merged = _merged_members(connection, store, request_ids)
    return PreparedAdoption(merged, _verified(merged, _segments(store)))


def adopt_cuts(
    connection: sqlite3.Connection,
    store: ResearchDataStore,
    live: dict[str, Any],
    *,
    request_ids: Sequence[str],
    project_id: str,
    data_class: Any = None,
    prepared: PreparedAdoption | None = None,
) -> dict[str, Any]:
    """Store the executed segmented cuts ``request_ids`` as one snapshot of ``project_id``.

    Runs inside the caller's transaction (a ``Store._mutate`` command, with its ``live``
    principal), which must roll back when this raises. Only the instance owner may adopt.
    ``data_class`` is an optional ``DataClassDeclaration`` or its dict, as for
    ``SnapshotStore.adopt_snapshot``. Without ``prepared`` the segments are verified here.

    ``created`` in the answer is false when the project already holds a snapshot of exactly these
    cuts; that snapshot is returned. A ``data_class`` that differs from its recorded one is
    refused with ``cut_bundle_already_adopted``."""
    if not connection.in_transaction:
        raise RuntimeError("adopt_cuts runs inside the caller's transaction")
    store._require_owner(connection, live)
    store._project(connection, live, project_id)
    declaration = parse_declaration(data_class)
    merged = _merged_members(connection, store, request_ids)
    if prepared is not None and prepared.merged != merged:
        raise CutAdoptionRefused(CUT_FILES_CHANGED, "the cuts are not the ones that were verified")
    existing = _existing(connection, project_id, merged)
    if existing is not None:
        recorded = snapshot_data_class(connection, existing)
        if declaration is not None and any(
            recorded.get(key) != value for key, value in declaration.model_dump(mode="json").items()
        ):
            raise CutAdoptionRefused(
                CUT_BUNDLE_ALREADY_ADOPTED, f"{existing!r} holds these cuts as another data class"
            )
        snapshot_available_at(connection, existing)  # refuses one that is no longer admitted
        return _response(connection, existing, created=False)

    segments = _segments(store)
    verification = _verified(merged, segments) if prepared is None else prepared.verification
    snapshot_id = _store(connection, live, project_id, merged, verification, segments)
    now = connection.execute(
        "SELECT created_at FROM source_snapshots WHERE id=?", (snapshot_id,)
    ).fetchone()[0]
    record = record_snapshot_data_class(connection, live, snapshot_id, declaration, now=now)
    refuse_relabelled_files(connection, live["org_id"], snapshot_id)
    response = _response(connection, snapshot_id, created=True)
    _record_events(connection, store, live, response, record, now)
    return response


def _merged_members(
    connection: sqlite3.Connection, store: ResearchDataStore, request_ids: Sequence[str]
) -> MergedCut:
    """The merged manifest of executed cuts whose rows may leave the data API."""
    _check_count(len(request_ids))
    merged = merge_cut_manifests([_member(connection, store, ident) for ident in request_ids])
    windows = sealed_windows.read_windows(connection)
    for source in json.loads(merged.manifest_bytes)["sources"]:
        store._check_export_window(windows, source["connector_id"], merged.manifest_bytes)
    return merged


def _member(connection: sqlite3.Connection, store: ResearchDataStore, request_id: str) -> MemberCut:
    """An executed cut's manifest file. It must be the manifest its request recorded; whether it
    is a segmented one is read from its version."""
    row = store._request_row(connection, request_id)
    if row["kind"] != "cut" or row["status"] != "succeeded":
        raise CutAdoptionRefused(CUT_NOT_READY, f"request {request_id!r} is not an executed cut")
    path = store.storage().cut_directory(request_id) / CUT_MANIFEST
    try:
        with path.open("rb") as handle:
            content = handle.read(MAX_CUT_MANIFEST_BYTES + 1)
    except OSError:
        raise CutAdoptionRefused(
            CUT_FILES_MISSING, f"request {request_id!r}: its cut manifest cannot be read"
        ) from None
    if len(content) > MAX_CUT_MANIFEST_BYTES:
        raise CutAdoptionRefused(
            CUT_MEMBER_INVALID, f"request {request_id!r}: its cut manifest is over 4 MiB"
        )
    member = MemberCut(request_id, content)
    manifest = _segmented(member)
    try:
        recorded = json.loads(row["result_json"])["manifest"]
        connectors = [source["connector_id"] for source in manifest["sources"]]
        same = manifest == recorded and connectors == [row["connector_id"]]
    except (TypeError, ValueError, KeyError, RecursionError):
        same = False
    if not same:
        raise CutAdoptionRefused(
            CUT_FILES_CHANGED, f"request {request_id!r}: its cut manifest is not the recorded one"
        )
    return member


def _segments(store: ResearchDataStore) -> SegmentStore:
    return store.storage().segment_store()  # type: ignore[attr-defined]


def _verified(merged: MergedCut, segments: SegmentStore) -> CutVerification:
    try:
        return verify_segmented_cut(merged.manifest_bytes, segments)
    except DatedRowError as failure:
        detail = str(failure)
    except OSError as failure:  # its text carries a path
        detail = f"a segment cannot be read ({type(failure).__name__})"
    raise CutAdoptionRefused(DATED_ROWS_INVALID, detail)


def _existing(connection: sqlite3.Connection, project_id: str, merged: MergedCut) -> str | None:
    """The project's snapshot of exactly these cuts, verified by the current verifier."""
    row = connection.execute(
        "SELECT s.id FROM research_cut_verifications v JOIN source_snapshots s "
        "ON s.id = v.snapshot_id WHERE s.project_id=? AND v.request_ids_json=? "
        "AND v.manifest_sha256=? AND v.verifier_version=? ORDER BY s.created_at, s.id LIMIT 1",
        (
            project_id,
            _canonical(list(merged.request_ids)),
            _sha256(merged.manifest_bytes),
            VERIFIER_VERSION,
        ),
    ).fetchone()
    return None if row is None else row[0]


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _store(
    connection: sqlite3.Connection,
    live: dict[str, Any],
    project_id: str,
    merged: MergedCut,
    verification: CutVerification,
    segments: SegmentStore,
) -> str:
    """Write the snapshot, its chunks and its verification; return its id."""
    content = merged.manifest_bytes
    listed = {entry["path"]: entry for entry in json.loads(content)["segments"]}
    if verification.manifest_sha256 != _sha256(content) or set(verification.chunk_hashes) != set(
        listed
    ):
        raise CutAdoptionRefused(
            CUT_VERIFICATION_MISMATCH, "the verification is not of the merged manifest"
        )
    for path, entry in listed.items():
        if not segments.has(entry["sha256"], entry["size"]):
            raise CutAdoptionRefused(DATED_ROWS_INVALID, f"{path}: the segment is not in the store")
    files = {path: (entry["size"], entry["sha256"]) for path, entry in listed.items()}
    files[CUT_MANIFEST] = (len(content), _sha256(content))
    inventory = WorkspaceInventory(
        INVENTORY_ROOT,
        tuple(InventoryEntry(path, *files[path]) for path in sorted(files)),
        (),
        sum(size for size, _sha in files.values()),
    )
    digest = inventory_digest(inventory)
    stored = validate_chunked_manifest(asdict(inventory), digest)
    # The cap bounds bytes held in SQLite; the segments' are not.
    enforce_project_chunk_cap(connection, project_id, len(content))

    snapshot_id, now = "snapshot_" + uuid.uuid4().hex, utc_now()
    insert_chunked_snapshot_rows(
        connection, snapshot_id, project_id, digest, stored, live["id"], now
    )
    seq = 0
    for entry in stored["entries"]:
        path = entry["relative_path"]
        if path == CUT_MANIFEST:
            seq = insert_chunks(connection, snapshot_id, path, content, seq)
            continue
        for chunk in verification.chunk_hashes[path]:
            connection.execute(
                "INSERT INTO snapshot_chunks VALUES (?, ?, ?, ?, ?, ?, X'')",
                (snapshot_id, seq, path, chunk["offset"], chunk["size"], chunk["sha256"]),
            )
            seq += 1
        snapshot_external_files.insert(
            connection, snapshot_id, path, entry["sha256"], entry["size"]
        )
    record_verification(
        connection,
        snapshot_id=snapshot_id,
        request_ids=merged.request_ids,
        verification=verification,
        verified_at=now,
    )
    # Read back as every later reader will: the chunk rows fit the inventory, and it is admitted.
    check_chunk_metadata(connection, snapshot_id, stored["entries"])
    if snapshot_available_at(connection, snapshot_id) != verification.available_at:
        raise CutAdoptionRefused(
            CUT_VERIFICATION_MISMATCH, "the stored snapshot is not available when its cut is"
        )
    return snapshot_id


def _response(connection: sqlite3.Connection, snapshot_id: str, *, created: bool) -> dict[str, Any]:
    """The adopted snapshot, read from its stored rows."""
    row = connection.execute(
        "SELECT s.project_id, s.digest, s.created_at, s.actor_principal_id, s.manifest_json, "
        "v.request_ids_json, v.manifest_sha256, v.row_count, v.available_at "
        "FROM source_snapshots s JOIN research_cut_verifications v ON v.snapshot_id = s.id "
        "WHERE s.id=?",
        (snapshot_id,),
    ).fetchone()
    inventory = json.loads(row["manifest_json"])
    return {
        "id": snapshot_id,
        "created": created,
        "project_id": row["project_id"],
        "digest": row["digest"],
        "chunked": True,
        "file_count": len(inventory["entries"]),
        "total_bytes": inventory["total_bytes"],
        "request_ids": json.loads(row["request_ids_json"]),
        "manifest_sha256": row["manifest_sha256"],
        "row_count": row["row_count"],
        "available_at": row["available_at"],
        "created_at": row["created_at"],
        "actor_principal_id": row["actor_principal_id"],
        "transfer_authorized": False,
        "data_class": snapshot_data_class(connection, snapshot_id),
    }


def _record_events(
    connection: sqlite3.Connection,
    store: ResearchDataStore,
    live: dict[str, Any],
    response: dict[str, Any],
    record: dict[str, Any],
    now: str,
) -> None:
    """The project's snapshot event, as every adoption writes, and the data API's audit event."""
    from .research_module_commands import _audit

    cut = {key: response[key] for key in ("request_ids", "manifest_sha256", "available_at")}
    adopted = {
        "snapshot_id": response["id"],
        "digest": response["digest"],
        "file_count": response["file_count"],
        "total_bytes": response["total_bytes"],
        "provenance": "imported_unverified",
        "classification": "unclassified",
        "chunked": True,
        "data_class": record,
        **cut,
        **decision_provenance(live),
    }
    store._event(
        connection, live, response["project_id"], None, "workspace.snapshot_adopted", 1, adopted
    )
    audited = {"snapshot_id": response["id"], "project_id": response["project_id"], **cut}
    _audit(connection, "research_data.cuts_adopted", "allowed", live["id"], audited, now)


__all__ = [
    "CUT_BUNDLE_ALREADY_ADOPTED",
    "CUT_BUNDLE_CONNECTOR_REPEATED",
    "CUT_BUNDLE_MANIFEST_TOO_LARGE",
    "CUT_BUNDLE_REQUEST_REPEATED",
    "CUT_BUNDLE_SEGMENT_CONFLICT",
    "CUT_BUNDLE_SHAPE_MISMATCH",
    "CUT_BUNDLE_SIZE_INVALID",
    "CUT_FILES_CHANGED",
    "CUT_FILES_MISSING",
    "CUT_MEMBER_INVALID",
    "CUT_MEMBER_NOT_SEGMENTED",
    "CUT_NOT_READY",
    "CUT_VERIFICATION_MISMATCH",
    "MAX_MEMBER_CUTS",
    "CutAdoptionRefused",
    "MemberCut",
    "MergedCut",
    "PreparedAdoption",
    "adopt_cuts",
    "merge_cut_manifests",
    "prepare_adoption",
]

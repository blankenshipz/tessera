"""Platform-owned storage jobs: interfaces and a reconcile dry run (lane 4).

Nothing here schedules itself, is registered with a timer, or is run by the API; an operator
calls these explicitly. The one job with a scheduled entry point is
``StageOutputPlacementJob``, through ``storage_placement_run`` (``tessera storage
placement-run`` and its example timer); the others are interfaces, dry runs or explicit
clean-up. No job deletes, tombstones or rewrites a published object; ``settle_uncertain``
only resolves publishes that never became live.

* ``ScrubJob``: re-reads references at ``sha256`` level in bounded batches and marks
  mismatches ``degraded`` (``verify_remote_references`` already implements one batch).
* ``ReconcileJob``: compares the reference rows with a backend's inventory.
  ``reconcile_dry_run`` is implemented: it lists ``missing`` (a live reference with no
  object), ``size_mismatch`` and ``orphan`` (an object under the profile's prefix that no
  reference or artifact placement names). It reads the backend listing only. References
  whose publish failed without proof that nothing was left behind are ``unconfirmed``.
* ``settle_uncertain``: resolves those, and stale open uploads, for one profile.
* ``reverify_degraded``: checks ``degraded`` references again (a hashed read) and makes the
  good ones ``active``.
* ``replica_audit``: lists the research-data provider's remote copies and compares each with
  the local working copy by HEAD. Reads only.
* ``LicenceCancelPlan``: for a cancelled licence, which references its policy's
  ``on_cancel`` would keep or tombstone, and which are still locked (``retain_until``).
* ``StageOutputPlacementJob``: places a bounded batch of succeeded stage outputs on the
  ``artifact_large`` profile and reads each back hashed (``stage_output_storage``). Unplaced
  when no profile is configured; ``storage_placement_run`` calls ``run_batch`` in bounded
  runs, never inside a campaign runner tick.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .licensed_labels import is_licensed_label
from .storage_refs import (
    LIVE_REF_STATES,
    UNCONFIRMED_ABORTS_FROM,
    StorageRef,
    StorageRefError,
    live_references,
)
from .store import DATABASE_NAME, LOCAL_ORG_ID, _connect

MAX_FINDINGS = 1000


class ScrubJob(Protocol):
    """Verify a bounded batch of references (hashed reads). Returns a report; never
    deletes. ``cursor`` lets a caller continue where the last batch stopped."""

    def run_batch(self, *, limit: int, cursor: str | None = None) -> dict[str, Any]: ...


class StageOutputPlacementJob:
    """The stage-output placement job (``ScrubJob``-shaped ``run_batch``): one bounded,
    idempotent batch per call, continuing from ``cursor`` (the report's ``next_cursor``)."""

    def __init__(
        self,
        state_dir: Path,
        *,
        org_id: str = LOCAL_ORG_ID,
        registry: Any = None,
        verify: str = "sha256",
        skip_terminal_held: bool = False,
        require_preflight: bool | None = None,
    ):
        self.state_dir = Path(state_dir)
        self.org_id = org_id
        self.registry = registry
        self.verify = verify
        self.skip_terminal_held = skip_terminal_held
        self.require_preflight = require_preflight

    def run_batch(self, *, limit: int, cursor: str | None = None) -> dict[str, Any]:
        from .stage_output_storage import place_stage_outputs

        return place_stage_outputs(
            self.state_dir,
            org_id=self.org_id,
            limit=limit,
            verify=self.verify,
            registry=self.registry,
            cursor=cursor,
            skip_terminal_held=self.skip_terminal_held,
            require_preflight=self.require_preflight,
        )


class ReconcileJob(Protocol):
    """Compare references with backend inventory. ``apply`` is intentionally absent until
    an owner-approved repair policy exists."""

    def dry_run(self, profile_id: str) -> ReconcileReport: ...


@dataclass
class ReconcileReport:
    profile_id: str
    backend_kind: str
    references: int = 0
    objects: int = 0
    missing: list[str] = field(default_factory=list)  # reference ids
    size_mismatch: list[str] = field(default_factory=list)  # reference ids
    orphans: list[str] = field(default_factory=list)  # opaque object keys (never names)
    unconfirmed: list[str] = field(default_factory=list)  # reference ids (failed publishes)
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return not (self.missing or self.size_mismatch or self.orphans or self.unconfirmed)

    def to_json(self) -> dict[str, Any]:
        return {
            "backend_kind": self.backend_kind,
            "dry_run": True,
            "missing": self.missing,
            "objects": self.objects,
            "ok": self.ok,
            "orphans": self.orphans,
            "profile_id": self.profile_id,
            "references": self.references,
            "size_mismatch": self.size_mismatch,
            "truncated": self.truncated,
            "unconfirmed": self.unconfirmed,
        }


def _note(target: list[str], value: str, report: ReconcileReport) -> None:
    if len(target) < MAX_FINDINGS:
        target.append(value)
    else:
        report.truncated = True


def _artifact_keys(connection: sqlite3.Connection, backend_kind: str) -> set[tuple[str, ...]]:
    try:
        rows = connection.execute(
            "SELECT tenant_namespace, project_namespace, object_key "
            "FROM project_artifact_placements WHERE backend_kind=?",
            (backend_kind,),
        ).fetchall()
    except sqlite3.OperationalError:
        return set()
    return {tuple(row) for row in rows}


def reconcile_dry_run(connection: sqlite3.Connection, registry, profile_id: str) -> ReconcileReport:
    """References for ``profile_id`` against its backend's listing. Read-only both ways."""
    backend = registry.backend(profile_id)
    report = ReconcileReport(profile_id=profile_id, backend_kind=backend.kind)
    expected: dict[tuple[str, str, str], StorageRef] = {}
    for ref in live_references(connection):
        if ref.profile_id == profile_id and ref.backend_kind == backend.kind:
            expected[(ref.tenant_namespace, ref.project_namespace, ref.object_key)] = ref
    # publishing rows may legitimately have an object (or a pending upload) already
    publishing = {
        tuple(row)
        for row in connection.execute(
            "SELECT tenant_namespace, project_namespace, object_key FROM storage_object_refs "
            "WHERE profile_id=? AND backend_kind=? AND state='publishing'",
            (profile_id, backend.kind),
        )
    }
    artifacts = _artifact_keys(connection, backend.kind)
    report.references = len(expected)
    seen: set[tuple[str, str, str]] = set()
    for tenant, project, key, size in backend.inventory():
        report.objects += 1
        name = (tenant, project, key)
        ref = expected.get(name)
        if ref is None:
            if name not in publishing and name not in artifacts:
                _note(report.orphans, key, report)
            continue
        seen.add(name)
        if size != ref.size:
            _note(report.size_mismatch, ref.ref_id, report)
    for name, ref in expected.items():
        if name not in seen:
            _note(report.missing, ref.ref_id, report)
    for (ref_id,) in connection.execute(
        f"SELECT r.ref_id {UNCONFIRMED_ABORTS_FROM} AND r.profile_id=? AND r.backend_kind=? "
        "ORDER BY r.ref_id",
        (profile_id, backend.kind),
    ):
        _note(report.unconfirmed, ref_id, report)
    return report


def settle_uncertain(state_dir: Path, registry, profile_id: str) -> list[dict[str, str]]:
    """Resolve one profile's stale open uploads and unconfirmed aborts
    (``StoragePublisher.settle_stale_uploads``). An ``uncertain`` outcome stays tracked."""
    from .storage_publish import StoragePublisher

    return StoragePublisher(Path(state_dir), registry).settle_stale_uploads(profile_id=profile_id)


def reverify_degraded(state_dir: Path, registry, profile_id: str | None = None) -> dict[str, Any]:
    """Check every ``degraded`` reference (of one profile) again: ``StoragePublisher.reverify``.
    ``ok`` when none stays degraded. The stage-output gate is used because it admits every
    class: stage outputs by lineage, the others as the licensed-input gate does. A refusal is
    that reference's outcome (its code); the references after it are still checked."""
    from .licensed_admission import LicensedAdmissionRefused
    from .stage_output_storage import stage_output_admission
    from .storage_publish import StoragePublisher

    state = Path(state_dir)
    connection = _connect(state / DATABASE_NAME)
    try:
        ref_ids = [
            row[0]
            for row in connection.execute(
                "SELECT ref_id FROM storage_object_refs WHERE state='degraded' "
                "AND (? IS NULL OR profile_id=?) ORDER BY ref_id",
                (profile_id, profile_id),
            )
        ]
    finally:
        connection.close()
    publisher = StoragePublisher(
        state, registry, admission=stage_output_admission(state, registry.config)
    )
    results = []
    for ref_id in ref_ids:
        try:
            outcome = publisher.reverify(ref_id)
        except (StorageRefError, LicensedAdmissionRefused) as error:
            # A gate refused (the licensed one with its own type), or the state changed meanwhile.
            outcome = error.code
        results.append({"outcome": outcome, "ref_id": ref_id})
    return {
        "checked": len(results),
        "ok": all(item["outcome"] == "restored" for item in results),
        "results": results,
    }


# -- replica audit -------------------------------------------------------------------------------

#: HEAD requests per audit unless told otherwise; the listing itself is always complete.
DEFAULT_MAX_HEADS = 10_000
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_AUDIT_SCOPES = ("logs", "custody", "cuts")


class ReplicaClient(Protocol):
    """What the audit needs from a provider, found by duck typing on the opened storage or on
    its ``client``. ``list(prefix)`` yields keys, ``(key, size)`` pairs or objects with a
    ``key``; ``head(key)`` returns None or an object with ``size`` and ``sha256``. A ``delete``
    is only reported as present: the audit never calls it."""

    def list(self, prefix: str) -> Iterable[Any]: ...

    def head(self, key: str) -> Any: ...


def _replica_client(storage: Any) -> tuple[Callable[[str], Iterable[Any]], Callable, bool]:
    for owner in (storage, getattr(storage, "client", None)):
        lister = next(
            (
                found
                for name in ("list", "list_objects")
                if callable(found := getattr(owner, name, None))
            ),
            None,
        )
        head = getattr(owner, "head", None)
        if lister is not None and callable(head):
            return lister, head, callable(getattr(owner, "delete", None))
    raise StorageRefError(
        "replica_audit_unsupported",
        "the configured storage provider cannot list its remote objects",
    )


def _listed_key(item: Any) -> str:
    if isinstance(item, tuple) and item:
        item = item[0]
    key = item if isinstance(item, str) else getattr(item, "key", None)
    if not isinstance(key, str):
        raise StorageRefError("replica_listing_invalid", "a listed object has no key")
    return key


def _connector_licensed(connector_id: str) -> bool:
    """Whether the connector's current label is licensed. One that is unknown or does not load
    cannot be classified and counts as licensed (fail closed, as for placement)."""
    from . import platform_artifacts_storage

    try:
        return is_licensed_label(platform_artifacts_storage.declared_licence_label(connector_id))
    except Exception:  # noqa: BLE001 - unclassifiable is licensed
        return True


def _cut_finding(directory: Path, licensed: Callable[[str], bool]) -> str | None:
    """A replicated cut must name only unlicensed sources in its local manifest. Without one
    nothing is known about its rows (the audit reads no remote content)."""
    from .dated_rows import CUT_MANIFEST

    try:
        sources = json.loads((directory / CUT_MANIFEST).read_bytes())["sources"]
        named = [(str(source["connector_id"]), str(source["licence_label"])) for source in sources]
    except (OSError, ValueError, KeyError, TypeError):
        return "cut_unclassified"
    if not named:
        return "cut_unclassified"
    if any(is_licensed_label(label) or licensed(connector) for connector, label in named):
        return "licensed_replica"
    return None


def _prefix_sha256(path: Path, size: int) -> str | None:
    """sha256 of the first ``size`` bytes, or None when the file is shorter."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while size > 0:
            chunk = handle.read(min(size, 1024 * 1024))
            if not chunk:
                return None
            digest.update(chunk)
            size -= len(chunk)
    return digest.hexdigest()


def _content_finding(info: Any, relative: tuple[str, ...], root: Path) -> str | None:
    """Compare a HEAD with what is known locally. Logs and journals only grow, so a remote
    one may be a prefix of the local file; every other object must be equal."""
    if info is None:
        return "missing"  # listed, then gone
    size, sha256 = getattr(info, "size", None), getattr(info, "sha256", None)
    if type(size) is not int or size < 0 or not isinstance(sha256, str):
        return "sha256_unrecorded"
    if relative[-2:-1] == (relative[-1][:2],) and _SHA256.match(relative[-1]):
        if sha256 != relative[-1]:  # raw custody is named by its digest
            return "content_mismatch"
    path = root.joinpath(*relative)
    if not path.is_file():
        return None  # the replica is the only copy; the working copy is a cache
    append_only = path.suffix == ".jsonl" and relative[0] in ("logs", "custody")
    if not append_only and path.stat().st_size != size:
        return "content_mismatch"
    return None if _prefix_sha256(path, size) == sha256 else "content_mismatch"


def replica_audit(
    storage: Any, root: Path, *, max_heads: int = DEFAULT_MAX_HEADS
) -> dict[str, Any]:
    """Every remote object of a replicating research-data provider: one listing, then a HEAD
    each. It downloads, writes and deletes nothing.

    Findings, counted per scope and owner (a connector or cut id): ``licensed_replica`` (the
    connector is licensed or unclassifiable **now**, so nothing of it may be off the box),
    ``cut_unclassified``, ``unknown_key`` (not in the provider's layout), ``missing``,
    ``sha256_unrecorded`` and ``content_mismatch``. ``ok`` needs none of them and a HEAD of
    every object that is not already a finding (``heads_truncated``)."""
    if type(max_heads) is not int or max_heads < 1:
        raise ValueError("max-heads must be at least 1")
    lister, head, can_delete = _replica_client(storage)
    prefix = str(getattr(storage, "prefix", "") or "").strip("/")
    base = f"{prefix}/v1/" if prefix else "v1/"
    connectors: dict[str, bool] = {}
    cuts: dict[str, str | None] = {}

    def licensed(connector_id: str) -> bool:
        if connector_id not in connectors:
            connectors[connector_id] = _connector_licensed(connector_id)
        return connectors[connector_id]

    def placement_finding(relative: tuple[str, ...]) -> str | None:
        if len(relative) < 3 or relative[0] not in _AUDIT_SCOPES:
            return "unknown_key"
        if any(part in ("", ".", "..") or "\\" in part for part in relative):
            return "unknown_key"  # never joined to a local path
        if relative[0] != "cuts":
            return "licensed_replica" if licensed(relative[1]) else None
        if relative[1] not in cuts:
            cuts[relative[1]] = _cut_finding(root / "cuts" / relative[1], licensed)
        return cuts[relative[1]]

    found: dict[tuple[str, str, str], int] = {}
    objects = heads = 0
    truncated = False
    for key in _keys(lister(base)):
        objects += 1
        relative = tuple(key[len(base) :].split("/")) if key.startswith(base) else ()
        finding = placement_finding(relative)
        if finding is None:
            if heads >= max_heads:
                truncated = True
                continue
            heads += 1
            finding = _content_finding(head(key), relative, root)
        if finding is not None:
            scope, owner = relative[:2] if finding != "unknown_key" else ("", "")
            name = (finding, scope, owner)
            found[name] = found.get(name, 0) + 1
    findings = [
        {"finding": finding, "objects": count, "owner": owner, "scope": scope}
        for (finding, scope, owner), count in sorted(found.items())
    ]
    return {
        "configured": True,
        "delete_supported": can_delete,
        "findings": findings[:MAX_FINDINGS],
        "findings_truncated": len(findings) > MAX_FINDINGS,
        "heads": heads,
        "heads_truncated": truncated,
        "objects": objects,
        "ok": not findings and not truncated,
    }


def _keys(listing: Iterable[Any]) -> Iterator[str]:
    for item in listing:
        yield _listed_key(item)


def run_replica_audit(state_dir: Path, *, max_heads: int = DEFAULT_MAX_HEADS) -> dict[str, Any]:
    """``replica_audit`` of the provider ``research-data.json`` names."""
    from .research_data_config import load_data_config
    from .storage_providers import resolve_storage, storage_root

    state = Path(state_dir)
    config = load_data_config(state)
    if config is None:
        return {"configured": False, "ok": True}
    root = storage_root(state, config)
    if root is None:
        raise StorageRefError("replica_audit_unsupported", "the provider has no local root")
    return replica_audit(resolve_storage(state, config), root, max_heads=max_heads)


def licence_cancel_plan(
    connection: sqlite3.Connection, licence_label: str, now: str, org_id: str = "org_local"
):
    """Dry run for a cancelled licence: what the approved (or revoked) policy's ``on_cancel``
    asks for. Lists reference ids only; changes nothing. ``held`` references (restored but
    not yet verified) are listed apart: ``verify-refs --release-held`` releases them.
    ``unconfirmed`` lists publishes in progress or failed without proof of absence: a copy may
    exist, so the licence is not cleared while any remains."""
    from .licensed_admission import cancelling_policy

    found = cancelling_policy(connection, licence_label, org_id)
    marks = ",".join("?" for _ in LIVE_REF_STATES)
    rows = connection.execute(
        f"SELECT ref_id, retain_until, held FROM storage_object_refs WHERE org_id=? "
        f"AND licence_label=? AND state IN ({marks}) ORDER BY ref_id",
        (org_id, licence_label, *sorted(LIVE_REF_STATES)),
    ).fetchall()
    unconfirmed = connection.execute(
        "SELECT ref_id FROM storage_object_refs WHERE org_id=? AND licence_label=? "
        "AND state='publishing' ORDER BY ref_id",
        (org_id, licence_label),
    ).fetchall()
    action = "tombstone" if found["policy"]["on_cancel"] == "delete" else "keep"
    plan = {"licence_label": licence_label, "on_cancel": found["policy"]["on_cancel"]}
    plan["policy_digest"] = found["digest"]
    plan["policy_status"] = found["status"]
    plan["dry_run"] = True
    plan[action] = [row[0] for row in rows if not row[2]]
    plan["held"] = [row[0] for row in rows if row[2]]
    plan["unconfirmed"] = [row[0] for row in unconfirmed]
    plan["locked_until"] = {row[0]: row[1] for row in rows if row[1] and row[1] > now}
    return plan

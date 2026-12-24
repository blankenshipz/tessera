"""Offline trim of stored route responses in idempotency rows (``tessera db trim-idempotency``).

Before ADR 0273 every remote route poll stored the whole route state, three or four times,
as idempotency responses on the internal route paths. Those rows are never pruned. This
command rewrites such rows, for FINISHED routes only, into exactly the digest stub that
ADR 0273 now writes for new rows, so a later retry behaves as it would for a new row:

* one-use server-key paths (``begin`` per action, the proxy claim and its recheck, the cleanup
  audit, the claim refusal) get ``{"idempotency_stub": "digest_only", ...}``; such a key is
  never sent twice, and a replay of the stub is refused;
* a receipt (``/internal/remote/<route>/receipts``) gets the stub plus ``route_id`` and
  ``revision``, but only when the route-state event at that revision exists in the same
  organization and its canonical digest equals the stored response's, so a retried receipt
  is answered from that event exactly as ``RemoteExecutionStore._saved_state`` does.

Anything else is left alone and counted as skipped with a closed reason: any other path
(campaign paths included), a route that is not provably finished, an unparsable or
already-stubbed response, a receipt whose saved state cannot be matched. Route-state events
are never touched and nothing is compacted (free pages go to SQLite's freelist).

The dry run (the default) opens the database read-only and changes nothing. ``--apply``
needs the services stopped (the maintenance lock and an exclusive probe, as ``tessera db
compact``) and a fresh restorable backup named with ``--backup``: restore's own in-place
verification must pass, its event watermark must equal the live database's, it must be
recent, and the backup's snapshot must hold every row about to change byte for byte. No backup
is ever created or deleted here (the operator takes the backup by hand; deploy never runs the
trim). Rows change in transactions of bounded size so the rollback journal (or, in WAL mode, the
write-ahead log) stays small; every run with ``--apply`` leaves a private JSON receipt under
``<state-dir>/db-idempotency-trim/`` with the rows changed, bytes before and after and a digest
of the change set.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import maintenance_lock, recovery
from .db_compact import _check_state, _open, _probe, _probe_readonly
from .store import StoreError, _parse_utc, canonical_digest, idempotency_stub

RECEIPT_DIR = "db-idempotency-trim"
DEFAULT_MAX_BACKUP_AGE = timedelta(hours=24)
DEFAULT_BATCH_BYTES = 256 << 20  # stored response bytes rewritten per transaction

_ROUTE = r"(?P<route>route_[0-9a-f]{32})"
# The internal route paths of ADR 0273, by how their stub is built.
_ONE_USE_PATHS = (
    re.compile(rf"^/internal/remote/{_ROUTE}/(create|start|stop|delete|observe)$"),
    re.compile(rf"^/internal/remote/{_ROUTE}/group-cleanup$"),
    re.compile(rf"^/internal/salad/{_ROUTE}/claim$"),
    re.compile(rf"^/internal/salad/{_ROUTE}/claim-refused$"),
)
_RECEIPT_PATH = re.compile(rf"^/internal/remote/{_ROUTE}/receipts$")

_CANDIDATES_SQL = (
    "SELECT rowid, principal_id, org_id, idempotency_key, method, path, response_json "
    "FROM idempotency WHERE method='POST' AND (path LIKE '/internal/remote/%' "
    "OR path LIKE '/internal/salad/%') ORDER BY rowid"
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _encode(value: dict[str, Any]) -> str:
    # Exactly how Store._mutate writes response_json.
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _latest_state(db: sqlite3.Connection, org_id: str, route_id: str) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT payload_json FROM events WHERE org_id=? AND event_type='remote_execution.state' "
        "AND json_extract(payload_json,'$.id')=? ORDER BY cursor DESC LIMIT 1",
        (org_id, route_id),
    ).fetchone()
    return None if row is None else json.loads(row[0])


def route_finished(
    db: sqlite3.Connection, org_id: str, state: dict[str, Any], moment: datetime
) -> bool:
    """The route is over and nothing on it is in flight; any doubt is False.

    The same record-only test the settled-group cleanup uses for "no grant, lease or route
    that could still act" (``salad_settled_cleanup._no_authority``): control confirmed the
    route ended (``route_end_confirmed``), the operation's grant is ``reconciled`` and every
    lease of that grant is past both its expiry and its hard expiry. In addition the newest
    effect has its receipt, so no claim or receipt for an open effect is pending. A worker
    could still poll such a route (observe has stop-only authority), but this trim does not
    depend on that never happening: rewritten rows replay exactly as ADR 0273's do.
    """
    from .campaign_provider_salad import route_end_confirmed

    try:
        effects, receipts = state["effects"], state["receipts"]
        operation_id = state["proposal"]["operation_id"]
        if not effects or not any(r.get("effect_id") == effects[-1]["id"] for r in receipts):
            return False
        if not route_end_confirmed(state):
            return False
        grant = db.execute(
            "SELECT g.id, g.status FROM external_operations o "
            "JOIN execution_grants g ON g.id=o.grant_id "
            "WHERE o.operation_id=? AND o.org_id=?",
            (operation_id, org_id),
        ).fetchone()
        if grant is None or grant["status"] != "reconciled":
            return False
        leases = db.execute(
            "SELECT expires_at, hard_expires_at FROM execution_leases WHERE grant_id=?",
            (grant["id"],),
        ).fetchall()
        return bool(leases) and all(
            _parse_utc(lease["expires_at"]) <= moment
            and _parse_utc(lease["hard_expires_at"]) <= moment
            for lease in leases
        )
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, StoreError):
        return False


def _saved_state(db: sqlite3.Connection, org_id: str, route_id: str, revision: int):
    row = db.execute(
        "SELECT payload_json FROM events WHERE org_id=? AND event_type='remote_execution.state' "
        "AND resource_revision=? AND json_extract(payload_json,'$.id')=? "
        "ORDER BY cursor DESC LIMIT 1",
        (org_id, revision, route_id),
    ).fetchone()
    return None if row is None else json.loads(row[0])


def _classify(
    db: sqlite3.Connection,
    row: sqlite3.Row,
    finished: dict[tuple[str, str], bool],
    moment: datetime,
) -> tuple[str, str | None]:
    """(outcome, new response_json): outcome is ``trim`` or a closed skip reason."""
    path = row["path"]
    match = next((p.match(path) for p in _ONE_USE_PATHS if p.match(path)), None)
    receipt = _RECEIPT_PATH.match(path)
    if match is None and receipt is None:
        return "skipped_other_path", None
    route_id = (match or receipt)["route"]
    try:
        response = json.loads(row["response_json"])
    except ValueError:
        return "skipped_unparsable", None
    if not isinstance(response, dict):
        return "skipped_unparsable", None
    if "idempotency_stub" in response:
        return "skipped_already_stub", None
    key = (row["org_id"], route_id)
    if key not in finished:
        state = _latest_state(db, row["org_id"], route_id)
        finished[key] = state is not None and route_finished(db, row["org_id"], state, moment)
    if not finished[key]:
        return "skipped_route_not_finished", None
    if match is not None:
        return "trim", _encode(idempotency_stub(response))
    revision = response.get("revision")
    if response.get("id") != route_id or type(revision) is not int:
        return "skipped_receipt_unmatched", None
    saved = _saved_state(db, row["org_id"], route_id, revision)
    if saved is None or canonical_digest(saved) != canonical_digest(response):
        return "skipped_receipt_unmatched", None
    return "trim", _encode(idempotency_stub(response, route_id=route_id, revision=revision))


def _plan(
    db: sqlite3.Connection, moment: datetime
) -> Iterator[tuple[str, sqlite3.Row, str | None]]:
    finished: dict[tuple[str, str], bool] = {}
    # A second cursor: the classification queries run on the same connection.
    reader = db.cursor().execute(_CANDIDATES_SQL)
    while True:
        row = reader.fetchone()
        if row is None:
            return
        outcome, stub = _classify(db, row, finished, moment)
        yield outcome, row, stub


def _change_line(row: sqlite3.Row, stub: str) -> str:
    return "\0".join(
        (
            row["principal_id"],
            row["org_id"],
            row["idempotency_key"],
            row["method"],
            row["path"],
            _sha(row["response_json"]),
            _sha(stub),
        )
    )


class _Tally:
    def __init__(self) -> None:
        self.outcomes: Counter[str] = Counter()
        self.bytes_before = 0
        self.bytes_after = 0
        self.change_set = hashlib.sha256()

    def add(self, outcome: str, row: sqlite3.Row, stub: str | None) -> None:
        self.outcomes[outcome] += 1
        if stub is not None:
            self.bytes_before += len(row["response_json"].encode("utf-8"))
            self.bytes_after += len(stub.encode("utf-8"))
            self.change_set.update(_change_line(row, stub).encode("utf-8") + b"\n")

    def report(self) -> dict[str, Any]:
        return {
            "rows_trimmed": self.outcomes["trim"],
            "rows_skipped": {k: v for k, v in sorted(self.outcomes.items()) if k != "trim"},
            "response_bytes_before": self.bytes_before,
            "response_bytes_after": self.bytes_after,
            "response_bytes_freed": self.bytes_before - self.bytes_after,
            "change_set_sha256": self.change_set.hexdigest(),
        }


def _verify_backup(
    db: sqlite3.Connection, backup: Path, moment: datetime, max_age: timedelta
) -> dict[str, Any]:
    """The backup must be restorable, recent and at the live event watermark."""
    if backup is None:
        raise StoreError("Trimming needs --backup: a fresh restorable backup of this database.")
    manifest = recovery.verify_restorable(Path(backup))
    try:
        created = _parse_utc(manifest["created_at"])
    except (StoreError, ValueError) as error:
        raise StoreError("Backup manifest has an unreadable creation time.") from error
    if not timedelta(0) <= moment - created <= max_age:
        raise StoreError(
            f"Backup is not fresh: taken {manifest['created_at']}, older than "
            f"{int(max_age.total_seconds())} s or in the future."
        )
    watermark = db.execute("SELECT COALESCE(MAX(cursor), 0) FROM events").fetchone()[0]
    if manifest["event_watermark"] != watermark:
        raise StoreError(
            "Backup does not match the live database (event watermark "
            f"{manifest['event_watermark']} != {watermark}); take a new backup first."
        )
    return manifest


def _snapshot(backup: Path) -> sqlite3.Connection:
    path = Path(backup) / recovery.BACKUP_DATABASE
    connection = sqlite3.connect(
        recovery._read_only_uri(path, True), uri=True, timeout=0, isolation_level=None
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA query_only=ON")
    except BaseException:
        connection.close()
        raise
    return connection


def _held_in_backup(snapshot: sqlite3.Connection, row: sqlite3.Row) -> bool:
    found = snapshot.execute(
        "SELECT response_json FROM idempotency WHERE principal_id=? AND org_id=? "
        "AND idempotency_key=? AND method=? AND path=?",
        (row["principal_id"], row["org_id"], row["idempotency_key"], row["method"], row["path"]),
    ).fetchone()
    return found is not None and found[0] == row["response_json"]


def _freelist(db: sqlite3.Connection) -> dict[str, int]:
    return {
        "page_size": db.execute("PRAGMA page_size").fetchone()[0],
        "page_count": db.execute("PRAGMA page_count").fetchone()[0],
        "freelist_pages": db.execute("PRAGMA freelist_count").fetchone()[0],
    }


def trim_idempotency(
    state_dir: Path,
    *,
    apply: bool = False,
    backup: Path | None = None,
    max_backup_age: timedelta = DEFAULT_MAX_BACKUP_AGE,
    batch_bytes: int = DEFAULT_BATCH_BYTES,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Plan (default) or apply the trim; return the plan or the receipt."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    state_dir = Path(state_dir)
    if type(batch_bytes) is not int or batch_bytes < 1:
        raise StoreError("--batch-bytes must be a positive integer.")
    if not apply:
        maintenance_lock.probe_exclusive(state_dir)
        database, _info = _check_state(state_dir, readonly=True)
        _probe_readonly(database)
        tally = _Tally()
        with closing(_open(database, readonly=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            for outcome, row, stub in _plan(db, moment):
                tally.add(outcome, row, stub)
            db.execute("ROLLBACK")
            pages = _freelist(db)
        return {"status": "dry_run", **tally.report(), **pages}
    if backup is None:
        raise StoreError("Trimming needs --backup: a fresh restorable backup of this database.")
    with maintenance_lock.exclusive(state_dir):
        database, _info = _check_state(state_dir)
        _probe(database, checkpoint=True)
        return _apply(state_dir, database, Path(backup), moment, max_backup_age, batch_bytes)


def _apply(
    state_dir: Path,
    database: Path,
    backup: Path,
    moment: datetime,
    max_age: timedelta,
    batch_bytes: int,
) -> dict[str, Any]:
    with closing(_open(database)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        try:
            manifest = _verify_backup(db, backup, moment, max_age)
        except BaseException:
            db.execute("ROLLBACK")
            raise
        with closing(_snapshot(backup)) as snapshot:
            return _rewrite(state_dir, db, snapshot, manifest, moment, batch_bytes)


def _rewrite(
    state_dir: Path,
    db: sqlite3.Connection,
    snapshot: sqlite3.Connection,
    manifest: dict[str, Any],
    moment: datetime,
    batch_bytes: int,
) -> dict[str, Any]:
    """Under the write lock ``_apply`` took: plan, check the backup holds each row, rewrite in
    bounded transactions. A receipt is written whatever happens from here on; on failure the
    uncommitted batch rolls back, committed batches stand (each row is a valid stub on its
    own, and a re-run skips them), and the error is raised after the receipt."""
    run_id = uuid.uuid4().hex
    receipt: dict[str, Any] = {
        "run_id": run_id,
        "status": "failed",
        "started_at": moment.isoformat(),
        "backup": {
            "backup_id": manifest["backup_id"],
            "sha256": manifest["sha256"],
            "created_at": manifest["created_at"],
            "event_watermark": manifest["event_watermark"],
        },
        "batches_committed": 0,
        "rows_committed": 0,
    }
    tally = _Tally()
    try:
        receipt["before"] = _freelist(db)
        # Plan everything first under the write lock; the plan keeps row ids, digests and
        # stubs only, never the large responses themselves.
        changes: list[tuple[int, str, str, int]] = []
        for outcome, row, stub in _plan(db, moment):
            if outcome == "trim" and not _held_in_backup(snapshot, row):
                outcome, stub = "skipped_not_in_backup", None
            tally.add(outcome, row, stub)
            if stub is not None:
                size = len(row["response_json"].encode("utf-8"))
                changes.append((row["rowid"], _sha(row["response_json"]), stub, size))
        pending, in_batch = 0, 0
        for rowid, old_sha, stub, size in changes:
            current = db.execute(
                "SELECT response_json FROM idempotency WHERE rowid=?", (rowid,)
            ).fetchone()
            if current is None or _sha(current[0]) != old_sha:
                raise StoreError("An idempotency row changed during the trim; stopped.")
            db.execute("UPDATE idempotency SET response_json=? WHERE rowid=?", (stub, rowid))
            pending += size
            in_batch += 1
            if pending >= batch_bytes:
                db.execute("COMMIT")
                receipt["batches_committed"] += 1
                receipt["rows_committed"] += in_batch
                pending, in_batch = 0, 0
                db.execute("BEGIN IMMEDIATE")
        db.execute("COMMIT")
        receipt["batches_committed"] += 1
        receipt["rows_committed"] += in_batch
        receipt["status"] = "trimmed"
    except BaseException as error:
        receipt["error"] = type(error).__name__
        raise
    finally:
        if db.in_transaction:
            db.execute("ROLLBACK")
        receipt.update(tally.report())
        receipt["after"] = _freelist(db)
        receipt["finished_at"] = datetime.now(UTC).isoformat()
        name = f"{moment.strftime('%Y%m%dT%H%M%S%f')}Z-{run_id}.json"
        _write_trim_receipt(state_dir / RECEIPT_DIR, name, receipt)
    return receipt


def _write_trim_receipt(directory: Path, name: str, receipt: dict[str, Any]) -> None:
    """Rows may already be committed: a failed receipt write is reported, never raised (it
    would also replace the trim's own error)."""
    from .storage_retention import _write_receipt

    receipt["receipt_written"] = True
    try:
        _write_receipt(directory, name, receipt)
    except OSError as error:
        receipt["receipt_written"] = False
        # The class name only: an OSError message carries local paths.
        receipt["receipt_error"] = type(error).__name__
        try:
            (directory / f".{name}.tmp").unlink()
        except OSError:
            pass

"""The control database's journal mode: offline switch, checkpoint and clean-stop checks.

SQLite stores the journal mode in the database file. In rollback-journal mode (``delete``) one
long read transaction parks every writer at COMMIT; in write-ahead-log mode (``wal``) readers
and the single writer do not block each other. Switching is a header change plus a checkpoint,
not a rewrite, so it is cheap at any database size, but it needs the database to itself.

* ``tessera db journal-mode --to wal|delete`` switches the stopped database. It takes the
  maintenance lock exclusively (``tessera serve`` and the Salad executor hold it shared), proves
  that no other connection has the file open, folds any WAL back into the database, switches,
  closes and then checks that the file header records the new mode and that no ``-wal``,
  ``-shm`` or ``-journal`` file remains. Each run that gets past the checks leaves a private JSON
  receipt under ``<state-dir>/db-journal-mode/``. ``--dry-run`` writes nothing.
* ``tessera db checkpoint`` does the same without changing the mode: it folds a WAL left by a
  crash (or the empty sidecars a read-only opener leaves behind) into the stopped database.
* ``require_no_live_wal`` is the services-stopped backup's check: a ``-wal`` file holding
  frames, or a hot rollback journal, means a service still has the database open or did not
  stop cleanly, and the backup refuses instead of copying a moving target.
* ``checkpoint_on_stop`` is what a long-running service calls as it exits: a best-effort
  ``wal_checkpoint(TRUNCATE)``. SQLite already checkpoints and removes the WAL when the last
  connection closes; this makes the stop explicit and is logged.

Nothing here changes the mode on its own: the live services keep whatever mode the file has.
A read-only connection (``mode=ro``) to a WAL database creates empty ``-wal``/``-shm`` files and
cannot remove them; they hold no data, the next read-write close removes them, and so does
``tessera db checkpoint``.
"""

from __future__ import annotations

import logging
import os
import stat
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import maintenance_lock
from .db_compact import SIDECARS, _check_state, _header_journal, _open, _probe
from .store import DATABASE_NAME, StoreError, _connect, bounded_lock_wait

RECEIPT_DIR = "db-journal-mode"
MODES = ("wal", "delete")
_HEADER = {"wal": "wal", "delete": "rollback"}
# How long a stopping service waits for the final checkpoint before giving up (it is best effort).
STOP_CHECKPOINT_WAIT_SECONDS = 5.0
_LOG = logging.getLogger(__name__)


def sidecar_sizes(database: Path) -> dict[str, int]:
    """Size of each ``-wal``/``-shm``/``-journal`` file next to ``database`` that exists."""
    sizes = {}
    for suffix in SIDECARS:
        try:
            info = os.lstat(f"{database}{suffix}")
        except FileNotFoundError:
            continue
        sizes[suffix] = info.st_size if stat.S_ISREG(info.st_mode) else -1
    return sizes


def require_no_live_wal(database: Path) -> None:
    """Refuse a services-stopped copy while the database may still be changing.

    A ``-wal`` file with frames in it, a hot ``-journal`` or a sidecar that is not a regular
    file means a service still has the database open or did not stop cleanly. Empty sidecars
    (a read-only opener's leftovers, or a WAL truncated by a checkpoint) hold no data."""
    sizes = sidecar_sizes(database)
    live = {suffix: size for suffix, size in sizes.items() if suffix != "-shm" and size != 0}
    if sizes.get("-shm") == -1:
        live["-shm"] = -1
    if live:
        described = ", ".join(
            f"{suffix} ({size} bytes)" if size >= 0 else f"{suffix} (not a regular file)"
            for suffix, size in sorted(live.items())
        )
        raise StoreError(
            f"The control database has a live journal next to it: {described}. A service still "
            "has it open or did not stop cleanly; stop every service, run `tessera db "
            "checkpoint`, then retry."
        )


def _write_receipt(state_dir: Path, moment: datetime, receipt: dict[str, Any]) -> None:
    """The change has already happened: a failed receipt write is reported, never raised."""
    from .storage_retention import _write_receipt as write

    name = f"{moment.strftime('%Y%m%dT%H%M%S%f')}Z-{receipt['run_id']}.json"
    try:
        write(state_dir / RECEIPT_DIR, name, receipt)
    except OSError as error:
        receipt["receipt_written"] = False
        receipt["receipt_error"] = type(error).__name__  # never the message: it has paths
        try:
            (state_dir / RECEIPT_DIR / f".{name}.tmp").unlink()
        except OSError:
            pass


def _refuse_stray_wal(database: Path, header: str) -> None:
    """A rollback-journal header with a non-empty WAL next to it is not a state SQLite leaves."""
    if header == "rollback" and sidecar_sizes(database).get("-wal", 0) != 0:
        raise StoreError(
            "A non-empty -wal file sits next to a rollback-journal database; nothing was changed."
        )


def switch_journal_mode(
    state_dir: Path,
    target: str | None,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Switch the stopped control database to ``target`` (``wal`` or ``delete``).

    ``target=None`` keeps the current mode and only checkpoints (``tessera db checkpoint``).
    Returns the receipt; ``clean`` is false when a sidecar file is still present afterwards."""
    if target is not None and target not in MODES:
        raise StoreError("The journal mode must be wal or delete.")
    started = clock()
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    state_dir = Path(state_dir)
    if dry_run:
        # Write-free: probe the maintenance lock instead of taking it, read the file read-only.
        maintenance_lock.probe_exclusive(state_dir)
        database = state_dir / DATABASE_NAME
        if database.is_file() and not database.is_symlink():
            _refuse_stray_wal(database, _header_journal(database))
        database, _info = _check_state(state_dir, readonly=True)
        header = _header_journal(database)
        before = "wal" if header == "wal" else "delete"
        return {
            "status": "dry_run",
            "journal_mode_before": before,
            "journal_mode_target": target or before,
            "change_needed": target is not None and target != before,
            "sidecars_before": sidecar_sizes(database),
        }
    with maintenance_lock.exclusive(state_dir):
        database = state_dir / DATABASE_NAME
        # Read before anything opens the file: an open may act on the sidecars it finds.
        if database.is_file() and not database.is_symlink():
            _refuse_stray_wal(database, _header_journal(database))
        sidecars_before = sidecar_sizes(database)
        database, _info = _check_state(state_dir)
        header_before = _header_journal(database)
        # Proves no other connection exists and, in WAL mode, folds the WAL back (TRUNCATE).
        reported_before = _probe(database, checkpoint=True)
        wanted = target or ("wal" if header_before == "wal" else "delete")
        connection = _open(database)
        try:
            try:
                result = connection.execute(f"PRAGMA journal_mode={wanted}").fetchone()[0]
                checkpoint = None
                if result.lower() == "wal":
                    checkpoint = list(
                        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    )
            except Exception as error:
                raise StoreError(
                    "The control database is open in another process; stop all services first."
                ) from error
        finally:
            connection.close()
        if result.lower() != wanted:
            raise StoreError(
                f"SQLite kept journal mode {result.lower()}; another connection may hold the "
                "database. Stop all services first."
            )
        header_after = _header_journal(database)
        sidecars_after = sidecar_sizes(database)
    if header_after != _HEADER[wanted]:
        raise StoreError("The database header does not record the requested journal mode.")
    if checkpoint is not None and checkpoint[0] != 0:
        raise StoreError("The final checkpoint was busy; another connection holds the database.")
    clean = not sidecars_after
    before = "wal" if header_before == "wal" else "delete"
    receipt = {
        "run_id": uuid.uuid4().hex,
        "status": (
            "checkpointed" if target is None else "unchanged" if before == wanted else "switched"
        ),
        "clean": clean,
        "database": DATABASE_NAME,
        "journal_mode_before": before,
        "journal_mode_reported_before": reported_before,
        "journal_mode_after": wanted,
        "sidecars_before": sidecars_before,
        "sidecars_after": sidecars_after,
        "started_at": moment.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "duration_seconds": round(clock() - started, 3),
        "receipt_written": True,
    }
    _write_receipt(state_dir, moment, receipt)
    return receipt


def checkpoint_on_stop(database: Path) -> list[int] | None:
    """Fold the WAL into the database as a service stops; never raises.

    Returns ``[busy, log_frames, checkpointed_frames]`` from ``wal_checkpoint(TRUNCATE)``, or
    None when the database is not in WAL mode or the checkpoint could not run. Another process
    that still has the database open keeps the files; the last one to close removes them.

    The journal mode comes from SQLite on this connection, never from a raw read of the
    header: other threads of the stopping service may still hold transactions, and closing
    a non-SQLite descriptor of the file would cancel their locks (ADR 0314)."""
    try:
        if not Path(database).is_file():
            return None
        with bounded_lock_wait(STOP_CHECKPOINT_WAIT_SECONDS):
            connection = _connect(Path(database))
            try:
                if str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                    return None
                result = list(connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
            finally:
                connection.close()
    except Exception as error:  # noqa: BLE001 - a stopping service must not fail on this
        _LOG.warning("wal_checkpoint_on_stop failed error=%s", type(error).__name__)
        return None
    _LOG.info("wal_checkpoint_on_stop busy=%s log_frames=%s checkpointed_frames=%s", *result)
    return result

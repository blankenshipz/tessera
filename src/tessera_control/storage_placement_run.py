"""The scheduled stage-output placement run (``tessera storage placement-run``).

One run drives ``storage_jobs.StageOutputPlacementJob`` through a bounded number of batches
and exits; a systemd timer (``deploy/systemd/tessera-stage-output-placement.timer``, an
example, never enabled by default) starts the next one. Per run:

1. **Configured?** Without an ``artifact_large`` placement the run answers
   ``configured: false`` with exit code 0: no request, no secret read, no file written. A real
   bucket without a recorded passing preflight ends the run as ``stopped``,
   ``preflight_required``, before any request.
2. **Alone?** It holds the maintenance lock shared (an offline compaction must not meet it)
   and a non-blocking run lock. Either one busy is ``skipped``, exit code 0. A restored
   (``held_restore``) state directory is skipped too: a held copy must not write to the
   bucket the live instance uses.
3. **Batches.** At most ``max_batches`` of ``limit`` attempts each, no new batch after
   ``MAX_SECONDS``. The cursor is saved after every batch, per organization and profile, so a
   killed run continues where it stopped. When the index is exhausted the cursor is cleared:
   the next run starts from the oldest output again, which is how failed and formerly held
   outputs are revisited. A lost or unreadable cursor only costs a rescan (placement is
   idempotent). A run that a transport or server error stopped is resumed at the output that
   stopped it, but only ``MAX_STOPS`` times in a row: then the cursor moves past that output
   (``skipped_after_stops`` in the receipt), so one bad object cannot hold back everything
   behind it. It is tried again after the wrap. A busy database or an unconfirmed publish is
   not about one object: such a stop never counts.
4. **Receipt.** ``<state>/storage-placement/receipts/<time>-<id>.json`` (0600), written as
   ``running`` before the first batch and rewritten at the end, so a run that was killed
   never reads as complete. It holds counts, cursors and closed codes: never an endpoint,
   bucket, object key, credential, URL, or a campaign, stage or file name.

Exit code 1 for a failing outcome (``outcomes_failed``), a stopped run (transport, server or
busy database) or an unusable configuration or database. ``starved`` marks a run that hit the
scan cap and attempted nothing: the cursor still moved, so the next run looks further. With
``skip_terminal_held`` (what the command uses) outputs held for good by recorded licence labels
are not scanned but counted (``held_excluded``), so what starved the run needs attention:
status ``failed``, reason ``starved``, exit code 1. Without it a stretch of held outputs alone
can starve a run, and ``starved`` stays informational.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import maintenance_lock
from .project_artifacts import ProjectArtifactStorageError
from .s3_compatible import RETRYABLE_KINDS
from .stage_output_storage import CURSOR as _CURSOR
from .stage_output_storage import MAX_LIMIT, SCAN_FACTOR, outcomes_failed
from .storage_backends import (
    STAGE_OUTPUT_CLASS,
    BackendRegistry,
    StorageBackendConfigError,
    load_backends_config,
)
from .storage_jobs import StageOutputPlacementJob
from .storage_retention import _write_receipt
from .store import DATABASE_NAME, LOCAL_ORG_ID, StoreError, _connect

DIRECTORY = "storage-placement"
RUN_LOCK = "run.lock"
RECEIPT_KEEP = 200
DEFAULT_LIMIT = 50
DEFAULT_MAX_BATCHES = 20
MAX_BATCHES = 100
#: No new batch starts after this long (a batch in progress is finished).
MAX_SECONDS = 1800
#: Consecutive runs one output may stop before the cursor moves past it.
MAX_STOPS = 3
STATUSES = ("running", "complete", "failed", "stopped", "skipped", "unconfigured")
#: Outcomes that never reached the backend: they do not count as attempts.
_NOT_ATTEMPTED = frozenset(
    {"held_local", "local_missing", "local_corrupt", "placed_licensed_violation"}
)
_CODE = re.compile(r"^[A-Za-z0-9_]{1,80}$")


def _directory(state: Path) -> Path:
    path = state / DIRECTORY
    path.mkdir(mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


@contextmanager
def _run_lock(state: Path) -> Iterator[None]:
    """Raises ``BlockingIOError`` when another run holds it."""
    descriptor = os.open(
        _directory(state) / RUN_LOCK,
        os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
        0o600,
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)  # closing releases the lock


# -- the persisted cursor ----------------------------------------------------------------------


def cursor_path(state_dir: Path, org_id: str, profile_id: str) -> Path:
    name = hashlib.sha256(json.dumps([org_id, profile_id]).encode()).hexdigest()[:32]
    return Path(state_dir) / DIRECTORY / f"cursor-{name}.json"


def _is_cursor(value: Any) -> bool:
    return isinstance(value, str) and _CURSOR.match(value) is not None


def _read_cursor(path: Path) -> tuple[str | None, str | None, int]:
    """``(cursor, stopped_at, stops)``: where to resume, the output that stopped the last runs
    and how many in a row. A file without the last two (an older one) has no stops. A bad
    file starts from the oldest output: a rescan, never a skipped output."""
    fresh = (None, None, 0)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        cursor = value["cursor"]
        stopped_at, stops = value.get("stopped_at"), value.get("stops", 0)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return fresh
    if cursor is not None and not _is_cursor(cursor):
        return fresh
    if stopped_at is None and type(stops) is int and stops == 0:
        return cursor, None, 0
    if _is_cursor(stopped_at) and type(stops) is int and 1 <= stops < MAX_STOPS:
        return cursor, stopped_at, stops
    return fresh


# -- one run -----------------------------------------------------------------------------------


def _held_restore(state: Path) -> bool:
    if not (state / DATABASE_NAME).is_file():
        return False  # a fresh state directory: opening it would create an empty database
    connection = _connect(state / DATABASE_NAME)
    try:
        row = connection.execute("SELECT state FROM control_recovery WHERE singleton=1").fetchone()
    finally:
        connection.close()
    return row is not None and row[0] == "held_restore"


class _Run:
    def __init__(self, state: Path, org_id: str, profile_id: str | None) -> None:
        self.state = state
        started = datetime.now(UTC)
        self.name = f"{started.strftime('%Y%m%dT%H%M%S%fZ')}-{uuid.uuid4().hex}.json"
        self.violations: set[str] = set()
        self.receipt: dict[str, Any] = {
            "kind": "stage_output_placement_run",
            "version": 1,
            "configured": True,
            "org_id": org_id,
            "profile_id": profile_id,
            "started_at": started.isoformat(),
            "finished_at": None,
            "status": "running",
            "reason": None,
            "exit_code": None,
            "batches": 0,
            "scanned": 0,
            "attempted": 0,
            "counts": {},
            "codes": {},
            "cursor_before": None,
            "cursor_after": None,
            "index_exhausted": False,
            "scan_capped_batches": 0,
            "starved": False,
            "skipped_after_stops": 0,
            "violations_truncated": False,
        }

    def save(self) -> None:
        _write_receipt(_directory(self.state) / "receipts", self.name, self.receipt)

    def finish(self, status: str, reason: str | None, exit_code: int) -> dict[str, Any]:
        self.receipt.update(
            status=status,
            reason=reason,
            exit_code=exit_code,
            finished_at=datetime.now(UTC).isoformat(),
        )
        try:
            self.save()
            receipts = sorted((self.state / DIRECTORY / "receipts").glob("*.json"), reverse=True)
            for old in receipts[RECEIPT_KEEP:]:
                old.unlink(missing_ok=True)
        except OSError:
            # No evidence on disk is a failed run, whatever was placed.
            self.receipt.update(status="failed", reason="receipt_unwritable", exit_code=1)
        return self.receipt

    def add(self, report: dict[str, Any], limit: int) -> None:
        """Fold one batch report into the receipt: counts and closed codes only."""
        receipt = self.receipt
        attempted = 0
        for item in report["outcomes"]:
            if item["outcome"] == "placed_licensed_violation":
                self.violations.add(str(item["ref_id"]))  # every batch lists them all again
                continue
            _count(receipt["counts"], item["outcome"])
            attempted += item["outcome"] not in _NOT_ATTEMPTED
            for field in ("error_kind", "code", "s3_code"):
                code = item.get(field)
                if code is not None:
                    _count(receipt["codes"], code if _CODE.match(str(code)) else "other")
        if self.violations:
            receipt["counts"]["placed_licensed_violation"] = len(self.violations)
        receipt["batches"] += 1
        receipt["scanned"] += report["scanned"]
        receipt["attempted"] += attempted
        receipt["scan_capped_batches"] += (
            attempted == 0 and report["scanned"] >= SCAN_FACTOR * limit
        )
        receipt["violations_truncated"] |= bool(report.get("violations_truncated"))
        if "held_excluded" in report:
            receipt["held_excluded"] = report["held_excluded"]
        for item in report.get("settled", ()):
            _count(receipt.setdefault("settled", {}), item["outcome"])


def _count(target: dict[str, int], name: str) -> None:
    target[name] = target.get(name, 0) + 1


def _batches(
    run: _Run,
    job: StageOutputPlacementJob,
    path: Path,
    *,
    limit: int,
    max_batches: int,
    clock: Callable[[], float],
    starved_fails: bool,
) -> dict[str, Any]:
    receipt = run.receipt
    cursor, stopped_at, stops = _read_cursor(path)
    receipt.update(cursor_before=cursor, cursor_after=cursor)
    run.save()  # before any request: a killed run stays visible as ``running``
    deadline = clock() + MAX_SECONDS
    failed = False
    stopped = None
    for _ in range(max_batches):
        report = job.run_batch(limit=limit, cursor=cursor)
        run.add(report, limit)
        failed = failed or outcomes_failed(report) or receipt["violations_truncated"]
        stopped = report["stopped"]
        # A stopped batch without a cursor of its own starts over where it began.
        cursor = report["next_cursor"] or (cursor if stopped else None)
        if not stopped:
            stopped_at, stops = None, 0
        elif stopped["error_kind"] in RETRYABLE_KINDS and report["stopped_cursor"]:
            # Counted per output, not per resume position: another output may be next there.
            stops = stops + 1 if report["stopped_cursor"] == stopped_at else 1
            stopped_at = report["stopped_cursor"]
            if stops >= MAX_STOPS:
                cursor, stopped_at, stops = stopped_at, None, 0
                receipt["skipped_after_stops"] += 1
        # Any other stop (busy, unconfirmed) neither counts nor clears the count.
        _write_receipt(
            path.parent,
            path.name,
            {"cursor": cursor, "stopped_at": stopped_at, "stops": stops, "version": 1},
        )
        receipt["cursor_after"] = cursor
        if stopped:
            break
        if cursor is None:
            receipt["index_exhausted"] = True
            break
        if clock() >= deadline:
            break
    receipt["starved"] = bool(
        receipt["scan_capped_batches"]
        and not receipt["attempted"]
        and not receipt["index_exhausted"]
    )
    if stopped:
        return run.finish("stopped", str(stopped["error_kind"]), 1)
    if failed:
        return run.finish("failed", "failing_outcomes", 1)
    if starved_fails and receipt["starved"]:
        return run.finish("failed", "starved", 1)
    return run.finish("complete", None, 0)


def placement_run(
    state_dir: Path,
    *,
    org_id: str = LOCAL_ORG_ID,
    limit: int = DEFAULT_LIMIT,
    max_batches: int = DEFAULT_MAX_BATCHES,
    registry: BackendRegistry | None = None,
    clock: Callable[[], float] = time.monotonic,
    skip_terminal_held: bool = False,
    require_preflight: bool | None = None,
) -> dict[str, Any]:
    """Run once (see the module docstring) and return the receipt; ``exit_code`` is in it.
    ``skip_terminal_held`` and ``require_preflight`` are those of ``place_stage_outputs``.
    Raises only ``ValueError``, for a bound out of range."""
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_LIMIT}")
    if type(max_batches) is not int or not 1 <= max_batches <= MAX_BATCHES:
        raise ValueError(f"max-batches must be 1 to {MAX_BATCHES}")
    state = Path(state_dir)
    try:
        config = registry.config if registry is not None else load_backends_config(state)
    except StorageBackendConfigError:
        return _Run(state, org_id, None).finish("failed", "config_invalid", 1)
    if config is None or STAGE_OUTPUT_CLASS not in config.placement:
        return {"configured": False, "exit_code": 0, "status": "unconfigured"}
    profile_id = config.placement[STAGE_OUTPUT_CLASS]
    run = _Run(state, org_id, profile_id)
    try:
        with maintenance_lock.shared(state), _run_lock(state):
            if _held_restore(state):
                return run.finish("skipped", "held_restore", 0)
            job = StageOutputPlacementJob(
                state,
                org_id=org_id,
                registry=registry or BackendRegistry(state, config),
                skip_terminal_held=skip_terminal_held,
                require_preflight=require_preflight,
            )
            return _batches(
                run,
                job,
                cursor_path(state, org_id, profile_id),
                limit=limit,
                max_batches=max_batches,
                clock=clock,
                starved_fails=skip_terminal_held,
            )
    except maintenance_lock.MaintenanceBusy:
        return run.finish("skipped", "maintenance_busy", 0)
    except BlockingIOError:
        return run.finish("skipped", "run_busy", 0)
    # Fixed reasons only: an exception's text never reaches a receipt.
    except StorageBackendConfigError:
        return run.finish("failed", "config_invalid", 1)
    except (StoreError, ProjectArtifactStorageError):
        return run.finish("failed", "storage_refused", 1)
    except sqlite3.Error:
        return run.finish("failed", "database_unusable", 1)
    except OSError:
        return run.finish("failed", "state_dir_unusable", 1)
    except Exception as error:  # noqa: BLE001 - a timer run ends with a receipt, not a traceback
        return run.finish("failed", f"unexpected_{type(error).__name__}", 1)


__all__ = [
    "DEFAULT_LIMIT",
    "DEFAULT_MAX_BATCHES",
    "STATUSES",
    "cursor_path",
    "placement_run",
]

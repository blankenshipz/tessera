"""``tessera deploy-upgrade``: one checked upgrade, dry-run unless told to execute (ADR 0099).

The steps a deploy took by hand, in order, each recorded in one receipt:

1. *preflight*: the deploy check over the plan's areas, and room for the backups on the backup
   filesystem (``disk_guard``). Anything that fails and is not fixed by this command (a pending
   migration, a removed config key) blocks the upgrade before a service is touched.
2. *stop*: the services that name a ``stop_argv``, last to first.
3. *backup*: a capped, SQLite-consistent backup of the state directory into the plan's backup
   directory (a new directory per run), checked against its digest and synced to disk.
4. *config fixes*: the removed keys dropped and each executor's ``source_revision`` re-pinned to
   the installed source with the plan's ``source_revision`` commit, each with the deploy-check
   receipt.
5. *migrate*: the existing explicit migration; the backup above is the confirmation it needs.
   Then *service venvs*: the release, and the optional packages already there, are reinstalled into
   each service's declared venv and the agent host's manifest is regenerated (after the stop,
   before the restart); a failure leaves the services stopped. A plan with a ``release_link``
   then has that symlink switched to the new release, always before the first restart.
6. *start*: the services in plan order, each restarted and waited on until healthy. Then every
   systemd service must run a process that started after its installed code was written.
7. *smoke*: the fixed cheap set: a second deploy check must be ready (schema current, configs
   clean, providers valid) and, if the plan asks, the synthetic networkless CPU smoke passes.
8. *backup retention*: only now, the automatic backups older than the newest
   ``keep_auto_backups`` (at least two) verified full ones are removed
   (``deploy_backup_retention``). A failure here is a warning, not a failed upgrade.
9. *receipt*: the outcome, the schema before and after, the backup, each step's duration.

A failure stops the run at that step and the receipt says which. Nothing is rolled back for the
operator: before the migration a failure restarts the services that were stopped (nothing has
changed), after it the services stay as they are and the receipt names the backup to restore.
The command never reads a secret, never contacts a provider and spends nothing.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import (
    deploy_backup_retention,
    deploy_check,
    deploy_check_cli,
    deploy_release_link,
    deploy_services,
    deploy_state,
    deploy_upgrade_services,
    deploy_venv_identity,
    disk_guard,
    recovery,
)
from . import deploy_config as config_fixes
from .backup_staging import _fsync_directory, fsync_file, staged_backup
from .deploy_service_state import AgentHosts, Inspector, managed
from .deploy_upgrade_plan import RESULT_OK, RESULT_OK_WITH_WARNINGS, SUCCESS_RESULTS
from .migrations import LATEST_SCHEMA_VERSION
from .salad_live_check import installed_source_pin
from .startup_checks import StartupCheck
from .store import DATABASE_NAME, StoreError, _parse_utc

RECEIPT_SCHEMA = "tessera.deploy-receipt.v1"
# Fixes this command makes itself; every other failing check blocks the upgrade.
SELF_FIXED = {"migrate", "drop_removed_keys", "refresh_source_pin"}


SNAPSHOT_NAME = "snapshot.sqlite3"
SNAPSHOT_MANIFEST = "snapshot-manifest.json"


CHECKPOINT_KIND = "schema-unchanged-checkpoint"
CHECKPOINT_MANIFEST = "checkpoint-manifest.json"
BACKUP_MODES = ("auto", "full")
_SQLITE_HEADER = b"SQLite format 3\x00"


class CheckpointRefused(ValueError):
    """The lightweight checkpoint cannot vouch for the database: take the full backup."""


def take_checkpoint(state_dir: Path, output: Path, *, quick_check: bool = True) -> dict[str, Any]:
    """The lightweight safety record for a deploy that changes no schema (ADR 0297).

    Taken only when the stored schema already equals this release's ``LATEST_SCHEMA_VERSION``,
    so no migration runs and the previous release can start against the database unchanged
    (rollback is starting the old release; there is nothing to restore). With the services
    stopped it proves the WAL is empty, the file is a whole SQLite database (header, and
    ``page_size * page_count`` equals the file size), optionally runs ``PRAGMA quick_check``,
    and records the schema version, size, page counts and a digest of ``sqlite_schema`` in a
    private manifest. Any doubt raises ``CheckpointRefused`` (the caller then takes the full
    backup); a live WAL raises the same ``StoreError`` the full backup would."""
    from .db_journal import require_no_live_wal

    database = state_dir / DATABASE_NAME
    require_no_live_wal(database)
    try:
        current = deploy_state._read_schema_version(state_dir)
    except Exception as error:
        raise CheckpointRefused(
            f"stored schema version unreadable ({type(error).__name__})"
        ) from None
    if current != LATEST_SCHEMA_VERSION:
        raise CheckpointRefused(
            f"stored schema v{current} is not this release's v{LATEST_SCHEMA_VERSION}"
        )
    if output.exists() or output.is_symlink() or not output.parent.is_dir():
        raise ValueError("The backup output must be a new directory under an existing directory.")
    stat = os.lstat(database)
    with open(database, "rb") as handle:
        if handle.read(len(_SQLITE_HEADER)) != _SQLITE_HEADER:
            raise CheckpointRefused("the database header is not SQLite format 3")
    try:
        connection = sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as error:
        raise CheckpointRefused(f"database not openable ({type(error).__name__})") from None
    try:
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        freelist = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
        rows = connection.execute(
            "SELECT type, name, tbl_name, COALESCE(sql, '') FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        check = "skipped"
        if quick_check:
            results = [row[0] for row in connection.execute("PRAGMA quick_check")]
            if results != ["ok"]:
                raise CheckpointRefused("PRAGMA quick_check did not return ok")
            check = "ok"
    except sqlite3.Error as error:
        raise CheckpointRefused(f"database not readable ({type(error).__name__})") from None
    finally:
        connection.close()
    if page_size * page_count != stat.st_size:
        raise CheckpointRefused("the file size does not equal page_size * page_count")
    if os.lstat(database).st_mtime_ns != stat.st_mtime_ns:
        raise CheckpointRefused("the database changed while it was checked")
    schema_digest = hashlib.sha256(
        json.dumps(rows, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()
    output.mkdir(mode=0o700)
    manifest = {
        "kind": CHECKPOINT_KIND,
        "schema_version": current,
        "bytes": stat.st_size,
        "page_size": page_size,
        "page_count": page_count,
        "freelist_count": freelist,
        "sqlite_schema_sha256": schema_digest,
        "quick_check": check,
    }
    deploy_check.write_private_json(output / CHECKPOINT_MANIFEST, manifest)
    return manifest


def take_backup(
    state_dir: Path,
    output: Path,
    *,
    max_bytes: int | None = None,
    mode: str = "full",
    quick_check: bool = True,
) -> dict[str, Any]:
    """The backup this command takes before it migrates.

    ``mode="auto"`` first tries the lightweight checkpoint (``take_checkpoint``, ADR 0297) and
    takes it when the stored schema is already this release's; anything it cannot vouch for
    falls back to the full backup below, with the reason recorded as ``checkpoint_refused``.
    ``mode="full"`` (the default here, and the plan's ``backup_mode: "full"`` or
    ``--full-backup``) always takes the full backup.

    ``tessera backup`` only accepts a database already at this release's schema, so it cannot
    back up the old-schema database an upgrade starts from. A current database gets that validated
    backup; an older one gets a pre-migration snapshot instead: SQLite's online backup of the
    database file alone (migrations change only the database), bounded by the same size cap, with
    a manifest that records its schema version and digest. It is restored by stopping the services
    and putting ``snapshot.sqlite3`` back as the database with the release that wrote it, not with
    ``tessera restore``."""
    # The services are stopped: a WAL still holding frames (or a hot journal) means one is not,
    # or one did not stop cleanly, and the copy would be of a moving target.
    from .db_journal import require_no_live_wal

    if mode not in BACKUP_MODES:
        raise ValueError(f"unknown backup mode {mode!r}")
    refused: str | None = None
    if mode == "auto":
        try:
            made = take_checkpoint(state_dir, output, quick_check=quick_check)
            _settle_backup(made, output)
            return made
        except CheckpointRefused as error:
            refused = str(error)
    if refused is not None:
        # The preflight sized this backup as a checkpoint, which needs no room; a copy does.
        room = _backup_room(output.parent, state_dir, [state_dir])
        if not room["ok"]:
            raise StoreError(f"The full backup does not fit: {room['reason']}.")
    require_no_live_wal(state_dir / DATABASE_NAME)
    current = deploy_state._read_schema_version(state_dir)
    if current == LATEST_SCHEMA_VERSION:
        manifest = recovery.backup_state(state_dir, output, max_bytes=max_bytes)
        made = {"kind": "validated", "schema_version": current, "manifest": bool(manifest)}
        if refused is not None:
            made["checkpoint_refused"] = refused
        # The real writer creates ``output`` or raises. Nothing there means the writer was replaced
        # (a test double), so there is nothing to settle; run_upgrade still refuses to migrate.
        if os.path.lexists(output):
            _settle_backup(made, output)
        return made
    limit = recovery.backup_byte_limit(max_bytes)
    database = state_dir / DATABASE_NAME
    size = os.lstat(database).st_size
    if size > limit:
        raise ValueError(f"The database ({size} bytes) exceeds the backup bound of {limit} bytes.")
    if output.exists() or output.is_symlink() or not output.parent.is_dir():
        raise ValueError("The backup output must be a new directory under an existing directory.")
    # Hidden until complete: a stopped or failed backup never leaves the final name behind.
    with staged_backup(output, kind="snapshot", manifest=SNAPSHOT_MANIFEST) as staging:
        destination = staging / SNAPSHOT_NAME
        source = sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            target = sqlite3.connect(destination)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        os.chmod(destination, 0o600)
        fsync_file(destination)
        digest, length = _hash_file(destination)
        manifest = {
            "kind": "pre-migration-snapshot",
            "schema_version": current,
            "bytes": length,
            "sha256": digest,
        }
        deploy_check.write_private_json(staging / SNAPSHOT_MANIFEST, manifest)
    if refused is not None:
        made = {**manifest, "checkpoint_refused": refused}
        _settle_backup(made, output)
        return made
    _settle_backup(manifest, output)
    return manifest


def _settle_backup(made: dict[str, Any], output: Path) -> None:
    """Check a backup this module just wrote against its digest and put it on disk. Raises, so a
    backup that is not whole fails the backup step before anything is migrated."""
    _verify_backup(made, output)
    _fsync_backup(output)


def _backup_estimate(state_dir: Path) -> int:
    """Bytes the full backup of ``state_dir`` writes: the database alone for a pre-migration
    snapshot, the database and the project objects for a validated bundle."""
    if deploy_state._read_schema_version(state_dir) == LATEST_SCHEMA_VERSION:
        return deploy_state._estimate_backup_bytes(state_dir)
    return os.lstat(state_dir / DATABASE_NAME).st_size


def _backup_room(backup_dir: Path, state_dir: Path, sources: list[Path]) -> dict[str, Any]:
    """``disk_guard.check_backup_room`` for the full backups of ``sources`` together, under the
    thresholds of ``state_dir``'s retention policy (the defaults without a readable one)."""
    from .storage_retention import load_policy

    try:
        policy = load_policy(state_dir)
    except Exception:  # an invalid policy file is reported by the deploy check's disk finding
        policy = None
    estimate = sum(_backup_estimate(source) for source in sources)
    room = disk_guard.check_backup_room(backup_dir, estimate, disk_guard.thresholds_from(policy))
    return {**room, "estimate_bytes": estimate}


def _room_refusal(run: _Run, plan: Any, *, checkpoint: bool) -> str | None:
    """The blocker when this run's backups do not fit on the backup filesystem, else ``None``.

    With ``checkpoint`` the main backup is expected to be a checkpoint, which copies nothing, so
    only the extra state directories need room."""
    main = Path(plan.state_dir)
    extras = _paths(plan.extra_state_dirs)
    if checkpoint and not extras:
        return None
    try:
        room = _backup_room(Path(plan.backup_dir), main, extras if checkpoint else [main, *extras])
    except Exception as error:  # an unreadable size or disk never lets a migration start
        return f"backup.disk_room (disk_unreadable: {type(error).__name__})"
    if room["ok"]:
        return None
    run.document["backup_room"] = room
    return (
        f"backup.disk_room ({room['reason']}: {room['free_bytes']} bytes free, "
        f"{room['required_bytes']} needed; free space on the backup filesystem, move the backup "
        "directory, or lower disk_warn_free_bytes in the retention policy)"
    )


_CHUNK = 1024 * 1024


def _hash_file(path: Path) -> tuple[str, int]:
    """SHA-256 and size of a file, read in bounded chunks (never the whole file at once)."""
    digest, total = hashlib.sha256(), 0
    with open(path, "rb") as file:
        while chunk := file.read(_CHUNK):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


class _CopyWriteError(OSError):
    """Writing the destination of a copy failed (full disk, read-only directory)."""


def _copy_private(source: Path, destination: Path) -> str:
    """Copy a file owner-only in bounded chunks and return its SHA-256.

    A failure on the destination side raises ``_CopyWriteError``; a source failure stays a plain
    ``OSError``."""
    digest = hashlib.sha256()
    try:
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        raise _CopyWriteError("the destination could not be opened") from None
    try:
        writer = os.fdopen(fd, "wb")
    except OSError:
        os.close(fd)
        raise _CopyWriteError("the destination could not be opened") from None
    done = False
    try:
        with open(source, "rb") as reader:
            while chunk := reader.read(_CHUNK):
                digest.update(chunk)
                try:
                    writer.write(chunk)
                except OSError:
                    raise _CopyWriteError("the destination could not be written") from None
            try:
                writer.flush()
            except OSError:
                raise _CopyWriteError("the destination could not be flushed") from None
        done = True
    finally:
        try:
            writer.close()
        except OSError:
            # A close-time failure is the destination's; an earlier failure keeps its own step.
            if done:
                raise _CopyWriteError("the destination could not be closed") from None
    return digest.hexdigest()


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def package_version() -> str | None:
    try:
        from importlib.metadata import PackageNotFoundError, version

        try:
            return version("tessera-control")
        except PackageNotFoundError:
            return None
    except ImportError:  # pragma: no cover
        return None


def _paths(values: list[str]) -> list[Path]:
    return [Path(value) for value in values]


def preflight(
    plan: Any, *, smoke: bool, startup: bool = True
) -> tuple[list[deploy_check.Finding], list[str]]:
    """The deploy-check findings and the ids that block this command from going on.

    ``startup=False`` leaves out the services' own ``--check-config`` runs (a resume before the
    venv reinstall, whose venvs may be half installed; the smoke runs them afterwards)."""
    findings = deploy_check_cli.gather(
        state_dir=Path(plan.state_dir),
        executor_configs=_paths(plan.executor_configs),
        live_configs=_paths(plan.live_configs),
        providers_file=None if plan.providers_file is None else Path(plan.providers_file),
        max_backup_bytes=plan.max_backup_bytes,
        smoke=smoke,
        # Each service's own ``--check-config`` under this release; after the install the same
        # checks validate the installed release (the smoke pass calls this again).
        startup_checks=[
            StartupCheck(s.config_check.program, tuple(s.config_check.args))
            for s in getattr(plan, "services", ())
            if s.config_check and startup
        ],
    )
    # The pin is refreshed only with the plan's commit; without one a stale pin blocks.
    fixed = SELF_FIXED if plan.source_revision is not None else SELF_FIXED - {"refresh_source_pin"}
    blocking = [
        item.check_id
        for item in findings
        if item.status == "fail" and (item.fix is None or item.fix.fix_id not in fixed)
    ]
    return findings, blocking


FocusedRunner = Callable[..., int]


def _default_focused_runner(files: list[str], root: Path, jobs: int) -> int:
    """Run the files with :func:`focused_tests.run`; pytest's output goes to stderr so the
    command's own report (``--format json``) stays the only thing on stdout."""
    from . import focused_tests

    def popen(command: list[str], **options: Any) -> subprocess.Popen:
        options.setdefault("stdout", sys.stderr)
        return subprocess.Popen(command, **options)

    with contextlib.redirect_stdout(sys.stderr):
        return focused_tests.run(files, root, jobs=jobs, popen=popen)


def checkout_head(root: Path) -> str | None:
    """The commit checked out at ``root``, or None when git cannot say."""
    done = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=False
    )
    head = done.stdout.strip()
    return head if done.returncode == 0 and head else None


def _focused_finding(status: str, summary: str, **detail: Any) -> deploy_check.Finding:
    return deploy_check.Finding("tests.focused", "tests", status, summary, detail)


def focused_preflight(
    plan: Any,
    *,
    execute: bool,
    blocked: bool,
    runner: FocusedRunner,
    clock: Callable[[], float],
) -> tuple[deploy_check.Finding, dict[str, Any]]:
    """The ``tests.focused`` preflight finding and its receipt entry.

    The focused tests for ``from_revision..source_revision`` are selected from the repository
    checkout at the plan's ``repo_root`` (default: the working directory). A dry run only lists
    them; an execute run runs them with the plan's concurrency cap before any service is stopped,
    and a failure blocks the upgrade. A selection that cannot map the changes blocks too: the
    upgrade never falls back to the full suite, and so does a checkout that is not at
    ``source_revision`` (its tests would not be the release's). Without a checkout the step is
    skipped and says so."""
    began = clock()
    jobs = plan.focused_tests_jobs
    entry: dict[str, Any] = {
        "from_revision": plan.from_revision,
        "to_revision": plan.source_revision,
        "jobs": jobs,
        "selected": 0,
        "files": [],
        "smoke": [],
        "unmapped": [],
        "safe_unmapped": [],
        "truncated": [],
        "broad": [],
        "narrowed": [],
        "reasons": {},
        "result": None,
        "duration_seconds": 0.0,
    }

    def done(status: str, result: str, summary: str) -> tuple[deploy_check.Finding, dict]:
        entry["result"] = result
        entry["duration_seconds"] = round(clock() - began, 3)
        keys = (
            "selected",
            "files",
            "smoke",
            "unmapped",
            "safe_unmapped",
            "truncated",
            "broad",
            "narrowed",
            "reasons",
            "jobs",
        )
        detail = {key: entry[key] for key in keys}
        return _focused_finding(status, summary, result=result, **detail), entry

    root = Path(plan.repo_root) if plan.repo_root is not None else Path.cwd()
    if not (root / "tests").is_dir() or not (root / "src").is_dir():
        return done(
            "skipped",
            "skipped",
            "skipped: no repository checkout (no tests/ and src/ at the plan's repo_root)",
        )
    from . import focused_tests

    try:
        # ``exact``: the files that differ between the two releases, also when from_revision is
        # not an ancestor of source_revision (the three-dot form would drop its own side).
        changed = focused_tests.changed_files(
            root, f"{plan.from_revision}..{plan.source_revision}", exact=True
        )
        selection = focused_tests.select(
            root, changed, overrides=focused_tests.load_overrides(root), smoke=True
        )
    except Exception as error:  # git cannot resolve the range, bad overrides
        return done(
            "fail",
            "error",
            f"focused tests could not be selected: {type(error).__name__}: {str(error)[:200]}",
        )
    files = list(selection.all_files)
    entry.update(
        selected=len(files),
        files=files,
        smoke=sorted(selection.smoke),
        unmapped=sorted(selection.unmapped),
        safe_unmapped=sorted(selection.safe_unmapped),
        truncated=list(selection.truncated),
        broad=sorted(selection.broad),
        narrowed=list(selection.narrowed),
    )
    if selection.unmapped:
        # Fail closed: any changed file with no test blocks, not only an empty selection. The
        # upgrade never falls back to the full suite and never goes ahead on a partial map; an
        # operator declares files safe to leave untested in the overrides file ([unmapped]).
        return done(
            "fail",
            "unmapped",
            f"no focused test maps to {len(selection.unmapped)} changed file(s); "
            "the upgrade does not fall back to the full suite",
        )
    head = checkout_head(root)
    if head != plan.source_revision:
        return done(
            "fail",
            "wrong-checkout",
            "the repository checkout is not at the plan's source_revision",
        )
    entry["reasons"] = _reason_counts(selection)
    if not execute:
        summary = ", ".join(f"{why} {count}" for why, count in entry["reasons"].items())
        return done(
            "ok",
            "listed",
            f"{len(files)} focused test file(s) selected, not run in a dry run"
            + (f" ({summary})" if summary else "")
            + _limits_note(entry),
        )
    if blocked:
        return done("skipped", "not-run", "not run: the preflight is already blocked")
    if not files:
        return done("ok", "nothing-selected", "no focused test is selected by the upgrade range")
    try:
        code = runner(files, root, jobs)
    except Exception as error:  # pytest could not be started
        return done("fail", "error", f"focused tests could not run: {type(error).__name__}")
    if code != 0:
        return done("fail", "failed", f"focused tests failed (exit {code}, {len(files)} file(s))")
    return done(
        "ok",
        "passed",
        f"{len(files)} focused test file(s) passed (jobs {jobs})" + _limits_note(entry),
    )


def _limits_note(entry: dict[str, Any]) -> str:
    """A short, honest note when the selection was cut, is broad or was narrowed by an override:
    the details are in the finding and the receipt."""
    parts = []
    if entry["truncated"]:
        parts.append(f"{len(entry['truncated'])} cut by a cap")
    if entry["broad"]:
        parts.append(f"{len(entry['broad'])} broad change(s)")
    if entry["narrowed"]:
        parts.append(f"{len(entry['narrowed'])} narrowed by an override")
    return f" [{', '.join(parts)}: see the receipt]" if parts else ""


def _reason_counts(selection: Any) -> dict[str, int]:
    """How many selected files each kind of reason (named, imports, smoke, ...) picked."""
    counts: dict[str, int] = {}
    for path in selection.all_files:
        for why in selection.reasons.get(path, []):
            counts[why] = counts.get(why, 0) + 1
    return dict(sorted(counts.items()))


def _observed_version(plan: Any) -> int | None:
    """The schema version stored right now, read-only; None when it cannot be read."""
    try:
        return deploy_state._read_schema_version(Path(plan.state_dir))
    except (ValueError, OSError):
        return None


def _schema(finding_list: list[deploy_check.Finding]) -> dict[str, Any]:
    for item in finding_list:
        if item.check_id == "state.schema":
            return dict(item.detail)
    return {}


class _Run:
    """The receipt as it is built; every step lands here whether it passed or not."""

    def __init__(
        self,
        plan: Any,
        execute: bool,
        clock: Callable[[], float],
        keep_auto_backups: int | None = None,
    ) -> None:
        self.plan = plan
        self.keep_auto_backups = deploy_backup_retention.require_keep(
            plan.keep_auto_backups if keep_auto_backups is None else keep_auto_backups
        )
        self.clock = clock
        self.began = clock()
        self.started_at = datetime.now(UTC)
        self.steps: list[dict[str, Any]] = []
        # A running service is not proven to run the release; the run still succeeds.
        self.unverified = False
        self.document: dict[str, Any] = {
            "schema": RECEIPT_SCHEMA,
            "mode": "execute" if execute else "dry-run",
            "source_revision": plan.source_revision,
            "package_version": package_version(),
            "result": RESULT_OK,
            "failed_step": None,
            "schema_version": {},
            "backup": None,
            "fixes": [],
            "services": [],
            "service_venvs": [],
            "agent_manifest": None,
            "service_processes": [],
            "smoke": [],
        }

    def step(
        self,
        name: str,
        ok: bool,
        detail: str,
        began: float | None = None,
        *,
        seconds: float | None = None,
        **extra: Any,
    ):
        if seconds is None:
            seconds = self.clock() - (self.began if began is None else began)
        seconds = round(seconds, 3)
        entry = {"step": name, "ok": ok, "seconds": seconds, "detail": detail, **extra}
        self.steps.append(entry)
        if not ok and self.document["failed_step"] is None:
            self.document["result"] = "failed"
            self.document["failed_step"] = name
        return entry

    def finish(self) -> dict[str, Any]:
        finished = datetime.now(UTC)
        if self.unverified and self.document["result"] == RESULT_OK:
            self.document["result"] = RESULT_OK_WITH_WARNINGS
        self.document.update(
            started_at=_stamp(self.started_at),
            finished_at=_stamp(finished),
            duration_seconds=round(self.clock() - self.began, 3),
            steps=self.steps,
        )
        return self.document


_FAILURE_MESSAGE_CHARS = 160
_ABSOLUTE_PATH = re.compile(r"(?<![\w.~-])/\S*")


def _failure(code: str, error: BaseException) -> str:
    """A stable code and the exception type; a StoreError also adds its message.

    StoreError messages are fixed operator sentences (recovery, store), so one is safe and
    says which bound refused (ADR 0265): it is put on one line, any absolute path is
    replaced by ``<path>`` and it is cut to 160 characters. Any other exception's message
    can carry a path or secret, so it records the type only."""
    name = type(error).__name__
    if not isinstance(error, StoreError):
        return f"{code} ({name})"
    message = " ".join(str(error).split())
    message = _ABSOLUTE_PATH.sub("<path>", message)[:_FAILURE_MESSAGE_CHARS]
    return f"{code} ({name}: {message})" if message else f"{code} ({name})"


def _not_stopped(plan: Any) -> list[str]:
    """Services this run cannot stop: no ``stop_argv``."""
    return [s.name for s in plan.services if not s.stop_argv]


def _left_stopped(plan: Any) -> str:
    """What a run that failed between the stop and the start leaves behind."""
    running = _not_stopped(plan)
    if not running:
        return "services left stopped"
    if len(running) == len(plan.services):
        return "no service was stopped or restarted"
    return f"services left stopped except {', '.join(running)} (no stop_argv)"


def _extra_dir_warnings(plan: Any) -> list[str]:
    """A warning per extra state directory when the plan stops at most one service: the service
    that owns an extra database must be listed with a ``stop_argv`` so it is quiescent before
    its backup. A heuristic, so a warning and never a blocker."""
    if sum(1 for s in plan.services if s.stop_argv) > 1:
        return []
    return [
        f"extra_state_dirs[{index}]: its owning service must be listed in services with a "
        "stop_argv so the database is quiescent before backup"
        for index in range(len(plan.extra_state_dirs))
    ]


def _unsafe_unstopped(plan: Any) -> list[str]:
    return [s.name for s in plan.services if not s.stop_argv and getattr(s, "writes_state", True)]


def _config_paths(plan: Any) -> list[Path]:
    return _paths([*plan.executor_configs, *plan.live_configs])


def _backup_configs(plan: Any, directory: Path) -> list[dict[str, Any]]:
    """Copy each config (owner-only) before a fix; the receipt records index and digest only."""
    paths = _config_paths(plan)
    if not paths:
        return []
    directory.mkdir(mode=0o700)
    rows = []
    for index, path in enumerate(paths):
        copy = directory / f"config-{index}.json"
        rows.append({"index": index, "sha256": _copy_private(path, copy)})
    return rows


def _service_rows(results: list[deploy_services.StepResult]) -> list[dict[str, Any]]:
    return [
        {
            "step": r.step,
            "name": r.name,
            "ok": r.ok,
            "seconds": round(r.seconds, 3),
            "detail": r.detail,
        }
        for r in results
    ]


# Phases of a started, unfinished provider route (``route_started`` is the executor's
# launch-pending state; ``executing`` has a running child).
ROUTE_HOLDING_PHASES = ("route_started", "executing")
# Phases in which the attempt holds an execution lease the executor must keep renewing
# (the executor's LEASE_HELD_PHASES plus the two route phases).
LEASE_HOLDING_PHASES = (
    "leased",
    "awaiting_review",
    "reviewed",
    "capability_ready",
    "route_proposed",
    "route_started",
    "executing",
)

_ROUTE_SQL = (
    "SELECT COUNT(*) FROM campaign_salad_attempts WHERE phase IN ("
    + ",".join(f"'{p}'" for p in ROUTE_HOLDING_PHASES)
    + ")"
)
# A lease is held when a Salad attempt in a lease-holding phase names it and its grant is
# still unresolved. Leases are never deleted or flagged released; the grant status and the
# lease's own expires_at are what say whether it is live.
_LEASE_SQL = (
    "SELECT l.expires_at FROM campaign_salad_attempts a "
    "JOIN execution_leases l ON l.id = a.lease_id "
    "JOIN execution_grants g ON g.id = l.grant_id "
    "WHERE a.phase IN ("
    + ",".join(f"'{p}'" for p in LEASE_HOLDING_PHASES)
    + ") AND g.status IN ('active','cancel_requested')"
)


@dataclass(frozen=True)
class LeaseSnapshot:
    """A read-only picture of what an executor stop would interrupt."""

    executing: int = 0
    route_holding: int = 0
    lease_holding: int = 0
    leases_lapsing: int = 0
    unreadable: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)


def salad_lease_snapshot(state_dir: Path, *, now: datetime, downtime_seconds: int) -> LeaseSnapshot:
    """Count the Salad attempts a stop would hurt, read-only (``mode=ro``).

    * ``executing``: attempts in phase ``executing`` (a restart loses the run, ADR 0160).
    * ``route_holding``: ``ROUTE_HOLDING_PHASES`` (a started route not yet ended).
    * ``lease_holding``: attempts in ``LEASE_HOLDING_PHASES`` whose execution lease is live
      (``expires_at`` in the future, grant active or cancel_requested).
    * ``leases_lapsing``: live leases with ``expires_at <= now + downtime_seconds``. The
      executor renews them and a stopped executor cannot, so each lapses during the stop.

    A missing database file is zero; a missing table (an older schema) is no data, noted; any
    other failure to read is ``unreadable`` (a blocking finding), never zero."""
    database = Path(state_dir) / DATABASE_NAME
    if not database.exists():
        return LeaseSnapshot()
    try:
        connection = sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return LeaseSnapshot(unreadable=True)
    try:
        executing = connection.execute(
            "SELECT COUNT(*) FROM campaign_salad_attempts WHERE phase='executing'"
        ).fetchone()[0]
        routes = connection.execute(_ROUTE_SQL).fetchone()[0]
        expiries = [row[0] for row in connection.execute(_LEASE_SQL)]
    except sqlite3.OperationalError as error:
        if "no such table" in str(error) or "no such column" in str(error):
            return LeaseSnapshot(notes=("no Salad lease tables in this schema: nothing to count",))
        return LeaseSnapshot(unreadable=True)
    except sqlite3.Error:
        return LeaseSnapshot(unreadable=True)
    finally:
        connection.close()
    horizon = now + timedelta(seconds=downtime_seconds)
    held = 0
    lapsing = 0
    for value in expiries:
        try:
            expiry = _parse_utc(value)
        except (TypeError, ValueError):
            held += 1  # an unreadable expiry cannot be called safe
            lapsing += 1
            continue
        if expiry <= now:
            continue  # already lapsed: nothing a stop can make worse
        held += 1
        if expiry <= horizon:
            lapsing += 1
    return LeaseSnapshot(int(executing), int(routes), held, lapsing)


def executing_salad_attempts(state_dir: Path) -> int:
    """How many Salad campaign attempts are ``executing`` (0 when there is no database)."""
    return salad_lease_snapshot(state_dir, now=datetime.now(UTC), downtime_seconds=0).executing


def latest_scheduled_backup(state_dir: Path, now: datetime) -> dict[str, Any] | None:
    """The newest verified, complete scheduled backup (ADR 0285) by its pass receipt, with its
    age; ``None`` when there is none. Reads only the receipt files, never the database."""
    from .backup_schedule import SCHEDULE_KEEP, latest_receipts

    for receipt in latest_receipts(Path(state_dir), SCHEDULE_KEEP):
        backup = receipt.get("backup")
        if (
            receipt.get("mode") != "apply"
            or receipt.get("status") != "complete"
            or not isinstance(backup, dict)
            or backup.get("verified") is not True
        ):
            continue
        try:
            finished = _parse_utc(str(receipt.get("finished_at")))
        except (TypeError, ValueError):
            continue
        age = (now - finished).total_seconds()
        if age < 0:
            continue  # a receipt from the future cannot vouch for anything
        return {
            "name": backup.get("name"),
            "finished_at": finished.isoformat().replace("+00:00", "Z"),
            "age_hours": round(age / 3600, 2),
        }
    return None


def scheduled_backup_freshness(plan: Any, now: datetime) -> dict[str, Any]:
    """Whether a recent enough scheduled backup exists for ``backup_mode: "auto"`` (ADR 0297):
    a checkpoint leaves no fresh restore point, so the newest scheduled backup must be younger
    than ``scheduled_backup_max_age_hours``; otherwise auto falls back to the full backup."""
    bound = int(getattr(plan, "scheduled_backup_max_age_hours", 26))
    try:
        latest = latest_scheduled_backup(Path(plan.state_dir), now)
    except Exception as error:  # noqa: BLE001 - unreadable receipts cannot vouch: fall back
        latest, unreadable = None, type(error).__name__
    else:
        unreadable = None
    fresh = latest is not None and latest["age_hours"] <= bound
    view: dict[str, Any] = {"latest": latest, "max_age_hours": bound, "fresh": fresh}
    if not fresh:
        view["reason"] = (
            f"scheduled backup receipts unreadable ({unreadable})"
            if unreadable
            else f"no verified scheduled backup newer than {bound} h (ADR 0285)"
            if latest is None
            else f"the newest verified scheduled backup is {latest['age_hours']} h old, "
            f"over {bound} h (ADR 0285)"
        )
    return view


GUARDIAN_SERVICE = "salad-safety"
# The only services readopt_executing_salad accepts: each must be positively recognised as not
# the guardian (ADR 0297). Service names are free-form, so anything else may be the guardian.
NON_GUARDIAN_SERVICES = frozenset({"control", "salad-executor"})
_GUARDIAN_MARKERS = ("salad-safety", "salad_safety", "guardian")


def _guardian_marked(service: Any) -> bool:
    """The service's name, program or stop/restart commands point at the guardian."""
    check = getattr(service, "config_check", None)
    if service.name == GUARDIAN_SERVICE or getattr(check, "program", None) == "salad-guardian":
        return True
    argv = [*service.restart_argv, *(getattr(service, "stop_argv", None) or [])]
    return any(marker in item.lower() for item in argv for marker in _GUARDIAN_MARKERS)


def recognised_non_guardian(service: Any) -> bool:
    """Positively not the guardian: an allow-listed name, no guardian program and no guardian
    unit or name in its commands. Anything else counts as a possible guardian (fail-closed)."""
    return service.name in NON_GUARDIAN_SERVICES and not _guardian_marked(service)


def restarts_guardian(plan: Any) -> bool:
    """Whether the plan visibly restarts the Salad guardian (every listed service is restarted):
    by name, by ``config_check.program`` or by a guardian unit in its commands."""
    return any(_guardian_marked(service) for service in plan.services)


def unrecognised_services(plan: Any) -> list[str]:
    """Services not positively recognised as non-guardian; readopt refuses while any exists."""
    return [s.name for s in plan.services if not recognised_non_guardian(s)]


def guardian_only(plan: Any) -> bool:
    """A plan whose only service is the guardian: no executor or control stop, so no lease
    stops being renewed. Positively identified by name (and no other program); anything else
    counts as an executor stop (fail-closed)."""
    return all(
        service.name == GUARDIAN_SERVICE
        and getattr(service.config_check, "program", "salad-guardian") == "salad-guardian"
        for service in plan.services
    )


def lease_guard(
    plan: Any,
    now: datetime,
    *,
    allow_executing_salad: bool,
    allow_lease_lapse: bool,
) -> tuple[LeaseSnapshot, list[str], list[str]]:
    """The snapshot, the blocking ids and the warnings for the stop about to happen.

    Restarting the Salad executor while a route's child runs loses that run by design: it ends
    ``unknown`` and the campaign blocks (v0.104.0 rule). Separately, leases last 150 s past
    their last renewal and the stopped executor renews none, so a stop of
    ``expected_downtime_seconds`` or longer lapses every lease that expires within it, and each
    lapse burns a requeue of its stage."""
    downtime = plan.expected_downtime_seconds
    snap = salad_lease_snapshot(Path(plan.state_dir), now=now, downtime_seconds=downtime)
    blocking: list[str] = []
    warnings: list[str] = []
    if snap.unreadable:
        blocking.append(
            "salad.lease_state (cannot read lease state from the database; a stop cannot be "
            "shown safe)"
        )
    wants_readopt = bool(getattr(plan, "readopt_executing_salad", False))
    unrecognised = unrecognised_services(plan)
    readopt = wants_readopt and not unrecognised
    if snap.executing and allow_executing_salad:
        warnings.append(
            f"{snap.executing} Salad attempt(s) executing; restart allowed by "
            "--allow-executing-salad"
        )
    elif snap.executing and readopt:
        # ADR 0297: the guardian is not restarted, so every frame stays watched; the executor's
        # live-check children outlive the stop and are re-adopted (ADR 0242).
        warnings.append(
            f"{snap.executing} Salad attempt(s) executing; the guardian is not restarted and the "
            "restarted executor re-adopts each live-check child (readopt_executing_salad)"
        )
    elif snap.executing and restarts_guardian(plan):
        blocking.append(
            f"salad.executing ({snap.executing} Salad attempt(s) executing and the plan restarts "
            "the guardian, which stops every frame whose input was delivered (ADR 0242): deploy "
            "the guardian separately when no route executes, deploy control and the executor "
            "alone with readopt_executing_salad, or pass --allow-executing-salad)"
        )
    elif snap.executing and wants_readopt:
        blocking.append(
            f"salad.executing ({snap.executing} Salad attempt(s) executing and "
            f"readopt_executing_salad applies only when every service is one of "
            f"{', '.join(sorted(NON_GUARDIAN_SERVICES))} and none runs or names the guardian; "
            f"not recognised as non-guardian: {', '.join(unrecognised)})"
        )
    elif snap.executing:
        blocking.append(
            f"salad.executing ({snap.executing} Salad attempt(s) executing: a restart loses the "
            "run; wait for it to finish, set readopt_executing_salad in a plan that does not "
            "restart the guardian, or pass --allow-executing-salad)"
        )
    if snap.leases_lapsing and guardian_only(plan):
        # No executor or control stop: the executor keeps renewing every lease.
        warnings.append(
            f"{snap.leases_lapsing} execution lease(s) expire within the downtime; not a "
            "blocker: the plan restarts only the guardian, so the executor keeps renewing them"
        )
    elif snap.leases_lapsing and not allow_lease_lapse:
        blocking.append(
            f"salad.lease_lapse ({snap.leases_lapsing} active execution lease(s) expire within "
            f"the expected downtime of {downtime}s and the stopped executor cannot renew them; "
            "leases are renewed to about 150 s, so a downtime of 150 s or more refuses "
            "whenever a lease is held; wait for the leases to end, shorten "
            "expected_downtime_seconds, or pass --allow-lease-lapse)"
        )
    elif snap.leases_lapsing:
        warnings.append(
            f"{snap.leases_lapsing} execution lease(s) will lapse during the stop; allowed by "
            "--allow-lease-lapse"
        )
    return snap, blocking, warnings


def run_upgrade(
    plan: Any,
    *,
    execute: bool,
    allow_executing_salad: bool = False,
    allow_lease_lapse: bool = False,
    full_backup: bool = False,
    auto_backup: bool = False,
    keep_auto_backups: int | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    runner: deploy_services.Runner = deploy_services.default_runner,
    probe: Callable[..., tuple[bool, str]] = deploy_services.probe_health,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    backup: Callable[..., dict[str, Any]] = take_backup,
    focused_runner: FocusedRunner = _default_focused_runner,
    inspector: Inspector | None = None,
) -> dict[str, Any]:
    """Run (or, by default, only plan) the upgrade and return its receipt document.

    ``inspector`` reads the systemd units and processes of a plan managed with ``systemctl``.

    ``focused_runner(files, root, jobs) -> exit status`` runs the plan's focused tests (only
    when the plan enables ``focused_tests``)."""
    run = _Run(plan, execute, clock, keep_auto_backups)
    began = clock()
    findings, blocking = preflight(plan, smoke=False)
    if execute:
        # The directories the run writes to are proven before a service is stopped: a run
        # never ends without its receipt or its backup because a path was wrong.
        for what, directory in (
            ("receipt directory", plan.receipt_dir),
            ("backup directory", plan.backup_dir),
        ):
            try:
                deploy_check.require_writable_directory(Path(directory), what)
            except ValueError as error:
                blocking.append(f"plan.{what.split()[0]}_dir ({error})")
        for index, extra in enumerate(plan.extra_state_dirs):
            try:
                deploy_check.require_writable_directory(
                    Path(extra), f"extra state directory {index}"
                )
            except ValueError as error:
                blocking.append(f"plan.extra_state_dirs.{index} ({error})")
    extra_before: list[deploy_check.Finding] = []
    for index, extra in enumerate(plan.extra_state_dirs):
        found = deploy_state.check_schema(Path(extra))
        extra_before.append(found)
        if found.status == "fail" and (found.fix is None or found.fix.fix_id not in SELF_FIXED):
            blocking.append(f"extra_state_dirs.{index}.{found.check_id}")
    for venv in plan.venvs:
        if not os.access(deploy_services.venv_python(venv), os.X_OK):
            blocking.append(f"service venv {venv} (no executable bin/python)")
    blocking.extend(_release_link_refusals(plan))
    inspector = inspector or Inspector()
    services_found = deploy_upgrade_services.preflight(plan, inspector)
    blocking.extend(services_found.blocking)
    if services_found.warnings:
        run.document.setdefault("warnings", []).extend(services_found.warnings)
    snap, lease_blocking, lease_warnings = lease_guard(
        plan,
        now(),
        allow_executing_salad=allow_executing_salad,
        allow_lease_lapse=allow_lease_lapse,
    )
    run.document["salad_executing"] = snap.executing
    run.document["salad_route_holding"] = snap.route_holding
    run.document["salad_lease_holding"] = snap.lease_holding
    run.document["salad_leases_lapsing"] = snap.leases_lapsing
    run.document["expected_downtime_seconds"] = plan.expected_downtime_seconds
    if snap.notes:
        run.document["salad_notes"] = list(snap.notes)
    blocking.extend(lease_blocking)
    if lease_warnings:
        run.document.setdefault("warnings", []).extend(lease_warnings)
    # backup_mode "auto" is opt-in (plan or --auto-backup); --full-backup always wins.
    backup_mode = "full" if full_backup else "auto" if auto_backup else plan.backup_mode
    if backup_mode == "auto":
        freshness = scheduled_backup_freshness(plan, now())
        run.document["scheduled_backup"] = freshness
        if not freshness["fresh"]:
            run.document.setdefault("warnings", []).append(
                f"backup_mode auto will take the full backup: {freshness['reason']}"
            )
    if extra_warnings := _extra_dir_warnings(plan):
        run.document.setdefault("warnings", []).extend(extra_warnings)
    unsafe = _unsafe_unstopped(plan)
    run.document["not_stopped"] = _not_stopped(plan)
    if execute:
        for name in unsafe:
            blocking.append(
                f"service.{name} (no stop_argv: it may still write the database; add a "
                "stop_argv or declare writes_state false)"
            )
    # The backups must fit before anything is stopped (audit P2-02); a dry run reports it too.
    # A state directory that cannot be read is already a blocker of its own.
    main_schema = _schema(findings)
    checkpoint = (
        backup_mode == "auto"
        and run.document["scheduled_backup"]["fresh"]
        and main_schema.get("current") is not None
        and main_schema.get("current") == main_schema.get("latest")
    )
    room_blocker = _room_refusal(run, plan, checkpoint=checkpoint)
    if room_blocker and not (blocking and "disk_unreadable" in room_blocker):
        blocking.append(room_blocker)
    # Deploy only from main at the target commit (ADR 0261); a dry run reports it too.
    blocking.extend(main_only_refusals(plan))
    if plan.focused_tests:
        # After the writable-directory proofs and before any service is stopped.
        finding, run.document["focused_tests"] = focused_preflight(
            plan, execute=execute, blocked=bool(blocking), runner=focused_runner, clock=clock
        )
        findings.append(finding)
        if finding.status == "fail":
            blocking.append(finding.check_id)
    before = _schema(findings)
    run.document["schema_version"] = {
        "before": before.get("current"),
        "latest": before.get("latest"),
    }
    # The stored version at each boundary of the run, so a change made by anything other than
    # the migrate step is placed in the window where it happened (see the migrate step).
    trace: dict[str, int | None] = {"preflight": before.get("current")}
    run.document["schema_trace"] = trace
    run.document["preflight"] = {
        "counts": deploy_check.build_report(findings)["counts"],
        "blocking": blocking,
        "checks": [
            {"id": item.check_id, "status": item.status, "summary": item.summary}
            for item in findings
        ],
    }
    run.step(
        "preflight", not blocking, "blocked by: " + ", ".join(blocking) if blocking else "ok", began
    )
    if blocking:
        return run.finish()
    if not execute:
        planned = _planned(plan, findings, inspector)
        # A pending migration makes this run's backup a snapshot, which fills no place.
        current = main_schema.get("current") == main_schema.get("latest")
        expected = None if checkpoint else "full" if current else "snapshot"
        block = _retain_backups(run, plan, execute=False, expect_new=expected)
        planned.insert(-1, _planned_retention(block))  # the receipt is written last
        run.document["planned"] = planned
        return run.finish()

    # The focused tests and every other preflight step can take minutes; read the lease state
    # again right before the stop so a lease taken or nearing expiry meanwhile still refuses.
    _snap, recheck_blocking, _warnings = lease_guard(
        plan,
        now(),
        allow_executing_salad=allow_executing_salad,
        allow_lease_lapse=allow_lease_lapse,
    )
    if recheck_blocking:
        run.step(
            "preflight:lease_recheck",
            False,
            "blocked by: " + ", ".join(recheck_blocking) + "; nothing was stopped",
        )
        return run.finish()

    agent_hosts = AgentHosts(plan, inspector)
    effects = _Effects(runner, probe, sleep, clock, inspector, agent_hosts)
    # Which units were already failing before anything was touched (ADR 0261): a minor unit
    # recorded unhealthy here only warns if it is still unhealthy after the start.
    run.document["pre_deploy_health"] = pre_deploy_health(plan, probe, agent_hosts)
    run.document["core_services"] = sorted(CORE_SERVICES)
    services = list(plan.services)
    pending = before.get("current") != before.get("latest")
    stopped = deploy_services.stop_services(services, runner, clock=clock)
    run.document["services"].extend(_service_rows(stopped))
    stop_failed = [r for r in stopped if not r.ok]
    for result in stopped:
        run.step(f"stop:{result.name}", result.ok, result.detail, seconds=result.seconds)
    # A stop that failed means the state may still be written to; do not copy or migrate it.
    if stop_failed:
        run.step("abort", False, "a service did not stop; nothing was changed")
        return run.finish()
    trace["after_stop"] = _observed_version(plan)

    def restore_services(reason: str) -> None:
        """Nothing was changed yet: bring back the services this run stopped."""
        if not any(s.stop_argv for s in services):
            return
        if pending:
            # The installed release needs the new schema; starting it against the old one
            # fails exactly when this recovery is needed. Leave the services stopped.
            run.step(
                "restore-services",
                False,
                f"{reason}; {_left_stopped(plan)}: a migration is pending, so start the "
                "previous release (or re-run this command)",
            )
            return
        tolerated = tolerated_failures(plan, run.document.get("pre_deploy_health"))
        # The release put back may be one whose agent host does not report a completed start.
        results = deploy_services.start_services(
            services,
            runner,
            probe=probe,
            sleep=sleep,
            clock=clock,
            tolerate=tolerated,
            own_check=agent_hosts.running,
        )
        run.document["services"].extend(_service_rows(results))
        restored = all(r.ok or (r.step == "health" and r.name in tolerated) for r in results)
        run.step("restore-services", restored, reason)

    # -- backup -------------------------------------------------------------------------
    began = clock()
    name = "backup-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    effective_mode, stale = backup_mode, None
    if backup_mode == "auto":
        # Re-read at the step: the preflight can be minutes old.
        freshness = scheduled_backup_freshness(plan, now())
        run.document["scheduled_backup"] = freshness
        if not freshness["fresh"]:
            effective_mode, stale = "full", freshness["reason"]
    if effective_mode != backup_mode and backup_mode == "auto":
        # The preflight sized this backup as a checkpoint, which needs no room; a copy does.
        main = Path(plan.state_dir)
        try:
            room = _backup_room(Path(plan.backup_dir), main, [main])
            short = None if room["ok"] else f"{room['reason']}"
        except Exception as error:  # an unreadable size or disk never lets a copy start unchecked
            room, short = None, f"disk_unreadable: {type(error).__name__}"
        if short is not None:
            if room is not None:
                run.document["backup_room"] = room
            run.step(
                "backup",
                False,
                f"backup_failed (disk room: {short}); the scheduled backup is no longer fresh, "
                "so a full backup is needed",
                began,
            )
            restore_services("backup failed before any change")
            return run.finish()
    try:
        made = backup(
            Path(plan.state_dir),
            Path(plan.backup_dir) / name,
            max_bytes=plan.max_backup_bytes,
            mode=effective_mode,
            quick_check=plan.checkpoint_quick_check,
        )
        # Nothing migrates on a backup that is not whole or not yet on disk. take_backup checks
        # and syncs what it wrote before it returns, so here its directory only has to exist; an
        # injected backup is checked here when its directory is still there (a test may remove the
        # backup directory after the main backup to see the extra backups' parent created again).
        if backup is take_backup:
            if not (Path(plan.backup_dir) / name).is_dir():
                raise ValueError("The backup was not created.")
        elif (Path(plan.backup_dir) / name).is_dir():
            _verify_backup(made, Path(plan.backup_dir) / name)
            _fsync_backup(Path(plan.backup_dir) / name)
    except Exception as error:  # a size bound, a bad directory, a damaged database or backup
        run.step("backup", False, _failure("backup_failed", error), began)
        restore_services("backup failed before any change")
        return run.finish()
    run.document["backup"] = {
        "name": name,
        "kind": made.get("kind"),
        "schema_version": made.get("schema_version"),
        "bytes": made.get("bytes"),
        "sha256": made.get("sha256"),
        "max_backup_bytes": plan.max_backup_bytes,
        "mode": backup_mode,
        "effective_mode": effective_mode,
    }
    if backup_mode == "auto":
        run.document["backup"]["latest_scheduled_backup"] = run.document["scheduled_backup"]
    if stale is not None:
        run.document["backup"]["checkpoint_refused"] = stale
    for key in ("checkpoint_refused", "sqlite_schema_sha256", "quick_check", "page_count"):
        if key in made:
            run.document["backup"][key] = made[key]
    if made.get("kind") == CHECKPOINT_KIND:
        run.step("backup", True, f"{name} (schema unchanged: checkpoint, no copy)", began)
    else:
        run.step("backup", True, name, began)
    trace["backup_snapshot"] = made.get("schema_version")
    trace["before_migrate"] = _observed_version(plan)

    # -- migrate, then config fixes ----------------------------------------------------------
    receipt_dir = Path(plan.receipt_dir)
    began = clock()
    try:
        receipt = deploy_state.apply_migrate(
            Path(plan.state_dir), receipt_dir, backup_confirmed=True
        )
    except Exception as error:
        run.step(
            "migrate",
            False,
            f"{_failure('migrate_failed', error)}; {_left_stopped(plan)}, backup {name}",
            began,
        )
        return run.finish()
    if receipt is not None:
        run.document["fixes"].append(
            {"fix": receipt["fix"], "receipt_sha256": receipt["receipt_sha256"]}
        )
    after = deploy_state.check_schema(Path(plan.state_dir))
    run.document["schema_version"]["after"] = after.detail.get("current")
    trace["after_migrate"] = after.detail.get("current")
    detail = _migrate_detail(run, trace, receipt, after)
    run.step("migrate", after.status == "ok", detail, began)
    if after.status != "ok":
        return run.finish()

    # -- extra state dirs: backup, verify, migrate each in order; the first failure stops the run
    # with the services left stopped (as for the main migrate) and later dirs untouched.
    extras: list[dict[str, Any]] = []
    run.document["extra_state_dirs"] = extras
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for index, extra_dir in enumerate(plan.extra_state_dirs):
        extra = Path(extra_dir)
        began = clock()
        extra_name = f"backup-extra{index}-{stamp}"
        row: dict[str, Any] = {"index": index, "backup": extra_name}
        extras.append(row)
        try:
            Path(plan.backup_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
            made = backup(
                extra,
                Path(plan.backup_dir) / extra_name,
                max_bytes=plan.max_backup_bytes,
                mode="full",
            )
            _verify_backup(made, Path(plan.backup_dir) / extra_name)
            _fsync_backup(Path(plan.backup_dir) / extra_name)
        except Exception as error:
            run.step(
                f"backup:{index}",
                False,
                f"{_failure('backup_failed', error)}; {_left_stopped(plan)}, later state "
                "directories untouched",
                began,
            )
            return run.finish()
        row.update(
            kind=made.get("kind"),
            backup_schema_version=made.get("schema_version"),
            bytes=made.get("bytes"),
            sha256=made.get("sha256"),
        )
        run.step(f"backup:{index}", True, extra_name, began)
        began = clock()
        try:
            extra_receipt = deploy_state.apply_migrate(extra, receipt_dir, backup_confirmed=True)
        except Exception as error:
            run.step(
                f"migrate:{index}",
                False,
                f"{_failure('migrate_failed', error)}; {_left_stopped(plan)}, backup {extra_name}",
                began,
            )
            return run.finish()
        if extra_receipt is not None:
            run.document["fixes"].append(
                {
                    "fix": extra_receipt["fix"],
                    "receipt_sha256": extra_receipt["receipt_sha256"],
                    "state_dir_index": index,
                }
            )
        extra_after = deploy_state.check_schema(extra)
        row["schema_version"] = {
            "before": extra_before[index].detail.get("current"),
            "after": extra_after.detail.get("current"),
        }
        run.step(
            f"migrate:{index}",
            extra_after.status == "ok",
            "migrated" if extra_receipt is not None else "nothing to migrate",
            began,
        )
        if extra_after.status != "ok":
            return run.finish()

    tolerated = tolerated_failures(
        plan, run.document.get("pre_deploy_health"), never=agent_hosts.names
    )
    return _continue_from(run, plan, "config-fixes", effects, backup_name=name, tolerated=tolerated)


@dataclass
class _Effects:
    """The injectable side effects one run uses (fakes in tests)."""

    runner: deploy_services.Runner
    probe: Callable[..., tuple[bool, str]]
    sleep: Callable[[float], None]
    clock: Callable[[], float]
    inspector: Inspector
    agent_hosts: AgentHosts

    def down(self, service: Any) -> str | None:
        """Why the agent host is not up after all once its probe passed; None for the others."""
        return deploy_upgrade_services.agent_host_down(service, self.inspector, self.sleep)


def _continue_from(
    run: _Run,
    plan: Any,
    point: str,
    effects: _Effects,
    *,
    backup_name: str,
    tolerated: frozenset[str],
    reuse_config_backups: list[dict[str, Any]] | None = None,
    resumed_not_before: float | None = None,
) -> dict[str, Any]:
    """Everything after the migrate, from ``point`` on: config fixes, service venvs, the release
    link, the executor source pin, the ordered start and the smoke. A fresh run enters at
    ``config-fixes``; a resumed run (ADR 0261) enters at its recorded step. Every step from
    ``point`` on runs; none is skipped.
    """
    runner, clock = effects.runner, effects.clock
    services = list(plan.services)
    name = backup_name
    receipt_dir = Path(plan.receipt_dir)
    order = ["config-fixes", "install-venvs", SWITCH_RELEASE, REFRESH_SOURCE_PIN]
    order += ["start", "verify-services", "smoke"]
    stage = point.split(":", 1)[0]
    stage = "start" if stage in {"restart", "health"} else stage
    entry = order.index(stage)

    # Config fixes run only after a successful migrate, so a failed migrate leaves the configs
    # (and the old release's keys) as they were. The originals are copied beside the backup
    # first so a rollback can put them back. The source pin is not refreshed here: it records the
    # installed source, which the install below replaces.
    if entry <= order.index("config-fixes"):
        began = clock()
        try:
            if reuse_config_backups is not None:
                # A resumed run keeps the copies of the originals the interrupted run made.
                config_backups = reuse_config_backups
            else:
                config_backups = _backup_configs(plan, Path(plan.backup_dir) / (name + "-configs"))
            if run.document["backup"] is not None:
                run.document["backup"]["config_backups"] = config_backups
            for path in _paths([*plan.executor_configs, *plan.live_configs]):
                receipt = config_fixes.apply_drop_removed_keys(path, receipt_dir)
                if receipt is not None:
                    run.document["fixes"].append(
                        {"fix": receipt["fix"], "receipt_sha256": receipt["receipt_sha256"]}
                    )
        except (ValueError, OSError) as error:
            run.step(
                "config-fixes",
                False,
                f"{_failure('config_fix_failed', error)}; {_left_stopped(plan)}, backup {name}",
                began,
            )
            return run.finish()
        applied = sum("carried_from" not in row for row in run.document["fixes"])
        run.step("config-fixes", True, f"{applied} applied", began)

    # -- reinstall the release into each registered service venv (services are stopped) -------
    if plan.venvs and entry <= order.index("install-venvs"):
        began = clock()
        installed = deploy_services.install_service_venvs(
            services,
            plan.release_source,
            runner,
            timeout=plan.venv_install_timeout_seconds,
            expected_version=package_version(),
            clock=clock,
            venv_of=plan.venv_of,
            packages_root=deploy_upgrade_services.packages_root(plan),
            extra_packages=plan.install_optional_packages,
        )
        for item in installed:
            run.document["service_venvs"].append(
                {
                    "venv": item.venv,
                    "services": list(item.services),
                    "release": plan.source_revision,
                    "version": item.version,
                    "ok": item.ok,
                    "error_class": item.error_class,
                    "mismatched_files": [] if item.mismatch is None else item.mismatch.rows(),
                    "mismatched_total": 0 if item.mismatch is None else item.mismatch.total,
                    "optional_packages": list(item.packages),
                }
            )
            _package_warnings(run, item)
            run.step(
                f"install-venv:{item.venv}",
                item.ok,
                _install_detail(item),
                seconds=item.seconds,
            )
        if len(installed) < len(plan.venvs) or not all(r.ok for r in installed):
            run.document["service_venvs"].extend(
                {
                    "venv": v,
                    "services": [s.name for s in services if plan.venv_of(s) == v],
                    "release": plan.source_revision,
                    "version": None,
                    "ok": False,
                    "error_class": "not_attempted",
                    "mismatched_files": [],
                    "mismatched_total": 0,
                    "optional_packages": [],
                }
                for v in plan.venvs[len(installed) :]
            )
            run.step(
                "install-venvs",
                False,
                f"a service venv was not refreshed; {_left_stopped(plan)}, backup {name}",
                began,
            )
            return run.finish()

    # -- the agent host's manifest, with the release just installed (services are stopped) -------
    if entry <= order.index("install-venvs"):
        manifest = deploy_upgrade_services.agent_manifest_path(plan, effects.inspector)
        if manifest is not None:
            began = clock()
            row = deploy_upgrade_services.refresh_agent_manifest(
                plan, manifest, effects.inspector, runner
            )
            run.document["agent_manifest"] = row
            made = f"{row['tools']} tools, {'replaced' if row['changed'] else 'unchanged'}"
            failed = (
                f"failed ({row['error_class']}): the agent host would refuse to start; "
                f"{_left_stopped(plan)}, backup {name}"
                + deploy_upgrade_services.trust_advice(row["error_class"] or "")
            )
            run.step("agent-manifest", row["ok"], made if row["ok"] else failed, began)
            if not row["ok"]:
                return run.finish()

    # -- the release link, before any restart of this run ----------------------------------------
    # A service reads its assets through the link once, at its start. This runs at every entry
    # point; one that restarts nothing only checks the link.
    if plan.release_link is not None and not _switch_release(
        run, plan, change=bool(_restarted_by(plan, point))
    ):
        return run.finish()

    # -- the executor source pin, once the code it records is installed --------------------------
    # This too runs at every entry point: an older release pinned before the install, and a resume
    # must not reach a restart or the smoke with that pin.
    if _refreshes_pin(plan) and not _refresh_source_pin(run, plan, point, backup_name=name):
        return run.finish()

    # -- start in order, wait for health ------------------------------------------------------
    if entry <= order.index("start"):
        first = 0
        skip_first_restart = False
        if ":" in point:
            kind, service_name = point.split(":", 1)
            first = [s.name for s in services].index(service_name)
            skip_first_restart = kind == "health"
            # Services before the resume point were started and healthy in the interrupted
            # run; they are checked (not restarted) so a resume never passes a dead one.
            if not _recheck_health(
                run, services[:first], effects, tolerated=tolerated, not_before=resumed_not_before
            ):
                run.step("start", False, "a service started before the resume point is down")
                return run.finish()
        if not _start_and_record(
            run,
            services[first:],
            effects,
            tolerated=tolerated,
            skip_first_restart=skip_first_restart,
            first_not_before=resumed_not_before,
        ):
            run.step("start", False, "a service did not restart or did not become healthy")
            return run.finish()
    elif not _recheck_health(
        run,
        services,
        effects,
        tolerated=tolerated,
        not_before=resumed_not_before,
        step=RECHECK_HEALTH,
    ):
        return run.finish()  # a resume after the start restarts nothing, so neither does its retry

    # -- every service process must be newer than the code installed for it ----------------------
    # It reads only, so a run resumed at the smoke repeats it: the new receipt then says itself
    # whether every service runs the release.
    if managed(plan):
        began = clock()
        rows, failures, warnings = deploy_upgrade_services.verify(
            plan, effects.inspector, tolerated=tolerated
        )
        run.document["service_processes"] = rows
        if warnings:
            run.document.setdefault("warnings", []).extend(warnings)
        checked = sum(1 for row in rows if row["ok"])
        run.step(
            "verify-services",
            not failures,
            "; ".join(failures) or f"{checked} service process(es) started after the install",
            began,
            # Named here too, so that a resume can tell them from the warnings it must keep.
            **({"warnings": warnings} if warnings else {}),
        )
        if failures:
            return run.finish()
        run.unverified = bool(warnings) or not all(row["ok"] for row in rows)

    # -- the fixed cheap smoke set ------------------------------------------------------------
    began = clock()
    post, _blocking = preflight(plan, smoke=bool(plan.smoke_cpu))
    smoke = [
        {"check": item.check_id, "status": item.status, "summary": item.summary}
        for item in post
        if item.status != "ok" or item.check_id in {"state.schema", "smoke.cpu"}
    ]
    not_ready = [item.check_id for item in post if item.status == "fail"]
    run.document["smoke"] = smoke
    run.step(
        "smoke",
        not not_ready,
        "ready" if not not_ready else "failing after upgrade: " + ", ".join(not_ready),
        began,
    )
    if run.document["failed_step"] is None:
        # Only behind a healthy release: a failed run keeps every backup.
        _retain_backups(run, plan, execute=True, own_backup=name)
    return run.finish()


def _retain_backups(run: _Run, plan: Any, *, execute: bool, **options: Any) -> dict[str, Any]:
    """Prune (or preview) the older automatic backups and record it; an error is a warning."""
    block = deploy_backup_retention.apply_retention(
        Path(plan.backup_dir),
        Path(plan.state_dir),
        run.keep_auto_backups,
        execute=execute,
        **options,
    )
    run.document["backup_retention"] = block
    if block["error"] is not None:
        run.document.setdefault("warnings", []).append(f"backup retention: {block['error']}")
    return block


def _planned_retention(block: dict[str, Any]) -> str:
    kept = [row["name"] for row in block["kept"]]
    if block["expects_new_backup"]:
        kept.insert(0, "the new backup")
    pruned = ", ".join(row["name"] for row in block["would_prune"]) or "none"
    return (
        f"once healthy: prune older automatic backups: {pruned}; "
        f"keep: {', '.join(kept) or 'none found'}; "
        f"floor: {block['floor']} full backups (storage retention policy: "
        f"{block['policy']['status'].replace('_', ' ')})"
    )


# The step that points the plan's release link at the new release.
SWITCH_RELEASE = "switch-release"


def _release_link_refusals(plan: Any) -> list[str]:
    """Why the plan's release link could not be switched, before anything is stopped."""
    if plan.release_link is None:
        return []
    try:
        deploy_release_link.check(plan.release_link)
    except (ValueError, OSError) as error:
        return [f"plan.release_link ({_failure('unusable', error)})"]
    return []


def _switch_release(run: _Run, plan: Any, *, change: bool) -> bool:
    """Point the release link at the target (``change``) or only check that it does; record it."""
    began = run.clock()
    wanted = plan.release_link
    previous = deploy_release_link.current_target(wanted)
    failure = None
    try:
        if change:
            deploy_release_link.switch(wanted)
        elif not deploy_release_link.points_at_target(wanted):
            failure = (
                "the release link does not point at the target and this resume restarts nothing, "
                "so it was not switched; run the full upgrade again"
            )
    except (ValueError, OSError) as error:
        failure = f"{_failure('switch_failed', error)}; no service was restarted"
    # Read back, so that a failure after the rename is still recorded as a change.
    changed = deploy_release_link.current_target(wanted) != previous
    run.document["release_link"] = {
        "link": wanted.link,
        "target": wanted.target,
        "previous_target": previous,
        "changed": changed,
        "ok": failure is None,
    }
    done = "switched to the new release" if changed else "already at the new release"
    run.step(SWITCH_RELEASE, failure is None, failure or done, began)
    return failure is None


# The step that pins each executor config to the source installed by this run.
REFRESH_SOURCE_PIN = "refresh-source-pin"


def _refreshes_pin(plan: Any) -> bool:
    """Without the plan's commit there is nothing to pin to: a stale pin blocks the preflight."""
    return plan.source_revision is not None and bool(plan.executor_configs)


def _config_copies_problem(run: _Run, plan: Any, backup_name: str) -> str | None:
    """Why a rollback could not put the executor configs back; None when their copies are whole."""
    rows = (run.document["backup"] or {}).get("config_backups")
    recorded = {
        row.get("index"): row.get("sha256")
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
    }
    copies = Path(plan.backup_dir) / (backup_name + "-configs")
    for index in range(len(plan.executor_configs)):  # they come first in _config_paths
        if recorded.get(index) is None:
            return f"the receipt records no copy of executor config {index + 1}"
        try:
            digest = _hash_file(copies / f"config-{index}.json")[0]
        except OSError as error:
            return f"the copy of executor config {index + 1} is unreadable ({type(error).__name__})"
        if digest != recorded[index]:
            return f"the copy of executor config {index + 1} does not match the receipt"
    return None


def _source_to_pin(plan: Any) -> tuple[Path | None, str | None]:
    """The directory whose source the executor pin must record (None: the one this process runs
    from), and why no pin can be right.

    The executor runs from a service venv and checks the pin against the source it imports there,
    while the smoke and ``deploy-check`` measure the source this process runs from. Only when every
    venv of the plan and this process hold the same source does the smoke speak for the executor.
    An editable venv is measured where its Python imports ``tessera_control`` from. A plan that
    installs no venv names none to measure, so the source of this process is all there is."""
    if not plan.venvs:
        return None, None
    roots: list[tuple[str, Path, str]] = []
    for venv in plan.venvs:
        root = deploy_venv_identity.core_root(venv)
        try:
            if root is None:
                raise ValueError("no tessera_control")
            roots.append((venv, root, installed_source_pin(plan.source_revision, root)))
        except (ValueError, OSError):
            return None, f"source_unmeasurable (the source installed in {venv} cannot be measured)"
    first, measured, pin = roots[0]
    for venv, _root, other in roots[1:]:
        if other != pin:
            return None, f"venvs_differ ({first} and {venv} hold different source)"
    try:
        own = installed_source_pin(plan.source_revision)
    except (ValueError, OSError):
        return None, "source_unmeasurable (the source this command runs from cannot be measured)"
    if own != pin:
        return None, (
            f"command_source_differs (this command runs from other source than {first} holds, so "
            "its smoke cannot check the pin; run it from that virtualenv, or from a checkout of "
            "the release without changed or extra .py files)"
        )
    return measured, None


def _refresh_source_pin(run: _Run, plan: Any, point: str, *, backup_name: str) -> bool:
    """Pin every executor config to the source installed now, and record it; False (nothing may be
    restarted or declared ready) when that is not possible.

    Nothing is pinned unless the smoke, which measures the source of this process, would judge the
    pin as the executor in its service venv does (``_source_to_pin``)."""
    began = run.clock()
    restarted = {service.name for service in _restarted_by(plan, point)}
    started = [service.name for service in plan.services if service.name not in restarted]
    left = "no further service was restarted" if started else _left_stopped(plan)
    changed = 0
    root: Path | None = None
    failure = _config_copies_problem(run, plan, backup_name)
    if failure is not None:
        failure = f"config_copies_missing ({failure})"
    else:
        root, failure = _source_to_pin(plan)
    if failure is not None:
        failure += "; no pin was changed"
    else:
        try:
            for path in _paths(plan.executor_configs):
                receipt = config_fixes.apply_refresh_source_pin(
                    path, Path(plan.receipt_dir), plan.source_revision, root=root
                )
                if receipt is not None:
                    changed += 1
                    run.document["fixes"].append(
                        {"fix": receipt["fix"], "receipt_sha256": receipt["receipt_sha256"]}
                    )
        except (ValueError, OSError) as error:
            failure = _failure("source_pin_failed", error)
    if changed and started:
        # A running executor holds the config it read at its start.
        run.document.setdefault("warnings", []).append(
            "the executor source pin changed after these services were started: "
            f"{', '.join(started)}; restart the executor if it is one of them"
        )
    run.step(
        REFRESH_SOURCE_PIN,
        failure is None,
        f"{changed} config(s) pinned to the installed source, "
        f"{len(plan.executor_configs) - changed} already pinned"
        if failure is None
        else f"{failure}; {left}, backup {backup_name}",
        began,
    )
    return failure is None


def _install_detail(item: deploy_services.VenvResult) -> str:
    done = [row["name"] for row in item.packages if row["ok"] and row["action"] != "not_in_release"]
    if item.ok:
        return f"installed {item.version}" + (
            f" and {len(done)} optional package(s): {', '.join(done)}" if done else ""
        )
    failed = [row["name"] for row in item.packages if not row["ok"]]
    where = f" in optional package(s) {', '.join(failed)}" if failed else ""
    files = "" if item.mismatch is None else f": {item.mismatch.text()}"
    return f"failed ({item.error_class}){where}{files}"


def _package_warnings(run: _Run, item: deploy_services.VenvResult) -> None:
    left = [row["name"] for row in item.packages if row["action"] == "not_in_release"]
    notes = []
    if left:
        notes.append(f"not in this release, left as installed: {', '.join(left)}")
    if item.unmet:
        notes.append(
            "optional packages are installed without dependencies and some are missing or "
            f"unsuitable: {'; '.join(item.unmet)}"
        )
    if notes:
        run.document.setdefault("warnings", []).extend(f"{item.venv}: {note}" for note in notes)


def _warn(run: _Run, name: str, reason: str) -> None:
    run.document.setdefault("warnings", []).append(
        f"health:{name}: {reason}; a minor unit already failing before the deploy "
        "(not a core unit), so the deploy went on"
    )


# The health step of a resume after the start. A failed one resumes where nothing is restarted.
RECHECK_HEALTH = "recheck-health"


def _recheck_health(
    run: _Run,
    services: list[Any],
    effects: _Effects,
    *,
    tolerated: frozenset[str],
    not_before: float | None,
    step: str = "health",
) -> bool:
    """Wait for the health of services the interrupted run started, without restarting them, and
    record it; False at the first one that is down. Their health file must be written at or after
    ``not_before``: a live process keeps writing it, a killed old process's file does not count."""
    for service in services:
        waited = deploy_services.wait_healthy(
            service,
            probe=effects.probe,
            sleep=effects.sleep,
            clock=effects.clock,
            not_before=not_before,
            own_check=effects.agent_hosts.ready,
            down=effects.down,
        )
        [row] = _service_rows([waited])
        run.document["services"].append(row)
        label, reason = f"{step}:{service.name}", waited.detail
        if not waited.ok and service.name in tolerated:
            row["tolerated"] = True
            _warn(run, service.name, reason)
            run.step(
                label,
                True,
                f"warning: {reason} (already failing before the deploy)",
                seconds=waited.seconds,
                warning=True,
            )
            continue
        run.step(
            label,
            waited.ok,
            f"still {reason} (started by the interrupted run)"
            if waited.ok
            else f"{reason}; started by the interrupted run and no longer healthy",
            seconds=waited.seconds,
        )
        if not waited.ok:
            return False
    return True


def _start_and_record(
    run: _Run,
    services: list[Any],
    effects: _Effects,
    *,
    tolerated: frozenset[str],
    skip_first_restart: bool = False,
    first_not_before: float | None = None,
) -> bool:
    """Start ``services`` in order and record each step; True when every service restarted
    and every one not tolerated became healthy. A tolerated failing health check is recorded
    as a warning step (ok) and in the receipt's warnings (ADR 0261)."""
    started = deploy_services.start_services(
        services,
        effects.runner,
        probe=effects.probe,
        sleep=effects.sleep,
        clock=effects.clock,
        tolerate=tolerated,
        skip_first_restart=skip_first_restart,
        first_not_before=first_not_before,
        own_check=effects.agent_hosts.ready,
        down=effects.down,
    )
    rows = _service_rows(started)
    for result, row in zip(started, rows, strict=True):
        if result.step == "health" and not result.ok and result.name in tolerated:
            row["tolerated"] = True
    run.document["services"].extend(rows)
    expected = {(s.name, "health") for s in services}
    expected |= {
        (s.name, "restart") for i, s in enumerate(services) if not (skip_first_restart and i == 0)
    }
    seen = set()
    for result in started:
        label = f"{result.step}:{result.name}"
        if result.step == "health" and not result.ok and result.name in tolerated:
            _warn(run, result.name, result.detail)
            run.step(
                label,
                True,
                f"warning: {result.detail} (already failing before the deploy)",
                seconds=result.seconds,
                warning=True,
            )
            seen.add((result.name, result.step))
            continue
        run.step(label, result.ok, result.detail, seconds=result.seconds)
        if result.ok:
            seen.add((result.name, result.step))
    return seen == expected


# -- pre-deploy health and the core units (ADR 0261) ----------------------------------------

# Units whose failing health check always halts a deploy. Every other plan service is a minor
# unit: if its health check was already failing in the pre-deploy snapshot, still failing after
# the start is a warning in the receipt, not a halt. A minor unit healthy before and failing
# after still halts.
CORE_SERVICES = frozenset({"control", "salad-executor", "salad-safety"})


def pre_deploy_health(
    plan: Any, probe: Callable[..., tuple[bool, str]], agent_hosts: AgentHosts
) -> dict[str, dict[str, Any]]:
    """Each plan service's health right before the stop: ``{name: {healthy, reason}}``. The
    reason is the probe's short reason, never file or response content. For an agent host it is
    whether the host itself runs."""
    rows: dict[str, dict[str, Any]] = {}
    for service in plan.services:
        try:
            healthy, reason = agent_hosts.running(service) or probe(service.health)
        except Exception as error:  # a probe must not stop the snapshot; unknown is unhealthy
            healthy, reason = False, f"probe failed ({type(error).__name__})"
        rows[service.name] = {"healthy": bool(healthy), "reason": str(reason)}
    return rows


def tolerated_failures(
    plan: Any, before: Any, *, never: frozenset[str] = frozenset()
) -> frozenset[str]:
    """The minor (non-core) units recorded unhealthy in the pre-deploy snapshot, without those in
    ``never``: an agent host is often stopped by hand before a deploy, and that must not turn a
    refused start after it into a warning."""
    if not isinstance(before, dict):
        return frozenset()
    return frozenset(
        s.name
        for s in plan.services
        if s.name not in CORE_SERVICES
        and s.name not in never
        and isinstance(before.get(s.name), dict)
        and before[s.name].get("healthy") is False
    )


# -- main only (ADR 0261) -------------------------------------------------------------------

MAIN_BRANCH = "main"


def source_checkout(root: Path) -> tuple[str | None, str | None]:
    """The branch checked out at ``root`` (None when detached or unknown) and its HEAD."""
    try:
        done = subprocess.run(
            ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        branch = done.stdout.strip() if done.returncode == 0 else None
        head = checkout_head(root)
    except (OSError, subprocess.SubprocessError):
        return None, None
    return branch or None, head


def main_only_refusals(plan: Any) -> list[str]:
    """Why this deploy may not run from its source checkout (empty when it may): the checkout
    at the plan's ``repo_root`` (default: the working directory) must be on ``main`` with HEAD
    equal to the plan's ``source_revision``."""
    if plan.source_revision is None:
        return [
            "source.main_only (the plan names no source_revision: a deploy runs only from main "
            "at the target commit)"
        ]
    root = Path(plan.repo_root) if plan.repo_root is not None else Path.cwd()
    branch, head = source_checkout(root)
    if branch != MAIN_BRANCH:
        where = f"branch {branch}" if branch else "a detached HEAD (or no git checkout)"
        return [
            f"source.main_only (the source checkout is on {where}, not {MAIN_BRANCH}; deploy "
            f"only from {MAIN_BRANCH}: check out {MAIN_BRANCH} at the target commit)"
        ]
    if head != plan.source_revision:
        return [
            f"source.main_only ({MAIN_BRANCH} is at {(head or 'an unknown commit')[:12]}, not "
            f"the target {plan.source_revision[:12]}; update {MAIN_BRANCH} to the target or "
            "set the plan's source_revision to it)"
        ]
    return []


# -- resume from a recorded step (ADR 0261) ---------------------------------------------------


class ResumeRefused(ValueError):
    """A resume was refused before anything changed; the message names no path or secret."""


# The resume points before the start: every plan service is still to be restarted.
_BEFORE_START = frozenset({"config-fixes", "install-venvs", SWITCH_RELEASE, REFRESH_SOURCE_PIN})


def plan_steps(plan: Any) -> list[str]:
    """The step names an execute run of ``plan`` records, in order."""
    names = ["preflight"]
    names += [f"stop:{s.name}" for s in reversed(list(plan.services)) if s.stop_argv]
    names += ["backup", "migrate"]
    for index in range(len(plan.extra_state_dirs)):
        names += [f"backup:{index}", f"migrate:{index}"]
    names.append("config-fixes")
    if plan.venvs:
        names.append("install-venvs")
    if plan.release_link is not None:
        names.append(SWITCH_RELEASE)
    if _refreshes_pin(plan):
        names.append(REFRESH_SOURCE_PIN)
    for service in plan.services:
        names += [f"restart:{service.name}", f"health:{service.name}"]
    if managed(plan):
        names.append("verify-services")
    names.append("smoke")
    return names


def resumable_steps(plan: Any) -> list[str]:
    """The steps a run can be resumed from: every idempotent step after the migrate."""
    steps = plan_steps(plan)
    return steps[steps.index("config-fixes") :]


def _resume_point(
    plan: Any, failed_step: str | None, resumed_from: str | None = None
) -> str | None:
    """The step a run that failed at ``failed_step`` resumes from (None when not resumable).
    ``resumed_from`` is the step that run was itself resumed from, if it was."""
    if failed_step is None:
        return None
    if failed_step in {SWITCH_RELEASE, REFRESH_SOURCE_PIN} and resumed_from not in {
        None,
        *_BEFORE_START,
    }:
        # That resume switches (or checks) the link and refreshes the pin first, with some
        # services already started: take up its own step again, not one that restarts them all.
        return resumed_from
    if failed_step.startswith("install-venv:"):
        return "install-venvs"  # every venv is reinstalled: the group is the idempotent step
    if failed_step == "agent-manifest":
        return "install-venvs" if plan.venvs else "config-fixes"  # it follows them
    if failed_step.startswith(f"{RECHECK_HEALTH}:"):
        return "verify-services" if managed(plan) else "smoke"
    return failed_step


def _carry_forward(
    run: _Run, plan: Any, point: str, stored: dict[str, Any], inspector: Inspector
) -> list[str]:
    """Copy into the new receipt what the recorded run did and a resume at ``point`` does not
    repeat: the restarts, the venv installs and the agent manifest. Each copied row names the
    receipt it was first recorded in (``carried_from``). Returns why the resume must not go on:
    a row that is missing or not ok, or a virtualenv or manifest that changed since.

    The recorded fixes and warnings are kept at every ``point``, except the warnings of a step the
    resume repeats: that step warns again if the cause is still there."""
    _carry_fixes_and_warnings(run, plan, point, stored)
    if point in {"config-fixes", "install-venvs"}:
        return []  # the resume does the rest again

    def rows(key: str) -> list[dict[str, Any]]:
        value = stored.get(key)
        found = value if isinstance(value, list) else [value]
        return [row for row in found if isinstance(row, dict) and row.get("ok") is True]

    def carried(row: dict[str, Any]) -> dict[str, Any]:
        return {"carried_from": stored["receipt_sha256"], **row}

    again = "run the full upgrade again"
    problems = []
    restarted = {r.get("name"): r for r in rows("services") if r.get("step") == "restart"}
    repeated = {service.name for service in _restarted_by(plan, point)}
    for service in plan.services:
        if service.name in repeated:
            continue
        if service.name in restarted:
            run.document["services"].append(carried(restarted[service.name]))
        else:
            problems.append(f"service.{service.name} (the receipt records no restart; {again})")

    problems += _started_before_switch(plan, repeated, stored)
    installs = {r.get("venv"): r for r in rows("service_venvs")}
    for venv in plan.venvs:
        if venv not in installs:
            problems.append(f"service_venv (the receipt records no install into {venv}; {again})")
            continue
        run.document["service_venvs"].append(carried(installs[venv]))
        error = deploy_upgrade_services.release_error(plan, venv)
        if error is not None:
            problems.append(f"service_venv ({venv} no longer holds the release: {error})")

    if plan.agent_manifest is False:
        return problems
    made = next(iter(rows("agent_manifest")), None)
    path = deploy_upgrade_services.agent_manifest_path(plan, inspector)
    if path is None and made is None:
        return problems  # no agent host: the full run has no such step either
    if made is None or (path is not None and made.get("path") != path):
        problems.append(f"agent_manifest (the receipt does not record that it was made; {again})")
        return problems
    run.document["agent_manifest"] = carried(made)
    try:
        digest = _hash_file(Path(made["path"]))[0]
    except OSError as error:
        problems.append(f"agent_manifest (it cannot be read: {type(error).__name__})")
    else:
        if digest != made.get("sha256"):
            problems.append(f"agent_manifest (it changed since the deploy made it; {again})")
        untrusted = deploy_upgrade_services.manifest_trust_problem(made["path"])
        if untrusted is not None:
            advice = deploy_upgrade_services.trust_advice(f"manifest_{untrusted}")
            problems.append(f"agent_manifest (the agent host would refuse it: {untrusted}{advice})")
    return problems


def _started_before_switch(plan: Any, repeated: set[str], stored: dict[str, Any]) -> list[str]:
    """The asset-serving services this resume does not restart and that are not proven to have
    started after the link was switched: switching it now would leave them on old assets."""
    wanted = plan.release_link
    if wanted is None:
        return []
    row = stored.get("release_link")
    switched = (
        isinstance(row, dict)
        and row.get("ok") is True
        and (row.get("link"), row.get("target")) == (wanted.link, wanted.target)
        and deploy_release_link.points_at_target(wanted)
    )
    return [
        f"service.{service.name} (it serves assets and is not proven to have started after the "
        "release link was switched; run the full upgrade again)"
        for service in plan.services
        if service.serves_assets and service.name not in repeated and not switched
    ]


def _carry_fixes_and_warnings(run: _Run, plan: Any, point: str, stored: dict[str, Any]) -> None:
    """Fixes are kept even when config-fixes runs again: it does not redo a fix already applied."""
    run.document["fixes"].extend(
        {"carried_from": stored["receipt_sha256"], **row}
        for row in stored.get("fixes") or []
        if isinstance(row, dict)
    )
    # Every resume checks each service's health and runs verify-services again.
    again = [f"health:{service.name}: " for service in plan.services]
    if point in {"config-fixes", "install-venvs"}:
        again += [f"{venv}: " for venv in plan.venvs]
    verified = [
        warning
        for step in stored.get("steps") or []
        if step.get("step") == "verify-services"
        for warning in step.get("warnings", [])
    ]
    kept = [
        warning
        for warning in stored.get("warnings") or []
        if not warning.startswith(tuple(again)) and warning not in verified
    ]
    if kept:
        run.document["warnings"] = list(dict.fromkeys(kept))


def _verified_receipt(path: Path, refuse: type[ValueError]) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
        document = json.loads(raw)
    except (OSError, ValueError):
        raise refuse("the receipt cannot be read as JSON") from None
    if not isinstance(document, dict) or document.get("schema") != RECEIPT_SCHEMA:
        raise refuse("not a deploy-upgrade receipt")
    claimed = document.pop("receipt_sha256", None)
    recomputed = deploy_check.sha256_hex(json.dumps(document, sort_keys=True).encode())
    if claimed != recomputed:
        raise refuse("the receipt digest does not match its content")
    document["receipt_sha256"] = claimed
    return document


def resume_upgrade(
    plan: Any,
    receipt_path: Path,
    from_step: str,
    *,
    runner: deploy_services.Runner = deploy_services.default_runner,
    probe: Callable[..., tuple[bool, str]] = deploy_services.probe_health,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    inspector: Inspector | None = None,
    keep_auto_backups: int | None = None,
) -> dict[str, Any]:
    """Continue an interrupted execute run from ``from_step`` (ADR 0261).

    The stored receipt must be an execute receipt in the plan's receipt directory with an intact
    digest, for the same target commit and package version, that failed exactly at
    ``from_step`` (an earlier step was already passed, a later one would be skipped). The stored
    schema must be the latest and equal what the receipt recorded after its migrate. Only the
    idempotent steps after the migrate resume; every step from ``from_step`` on runs again and
    the new receipt records the resume, with the earlier restarts, venv installs, agent manifest,
    fixes and warnings carried over (``_carry_forward``) and every service's health checked again.
    Raises :class:`ResumeRefused` before anything changes.
    """
    # Every resumed health wait (and the check of a unit started before the resume point)
    # needs a health file written after this resume began, never an old process's file.
    resumed_at = wall()
    resumable = resumable_steps(plan)
    if from_step not in resumable:
        raise ResumeRefused(
            f"{from_step!r} is not a resumable step of this plan; resumable steps: "
            + ", ".join(resumable)
            + " (earlier steps are not idempotent: run the full upgrade again)"
        )
    receipt_path = Path(receipt_path)
    try:
        inside = receipt_path.resolve().parent == Path(plan.receipt_dir).resolve()
    except OSError:
        inside = False
    if not receipt_path.is_absolute() or not inside:
        raise ResumeRefused("the receipt must be an absolute path in the plan's receipt directory")
    stored = _verified_receipt(receipt_path, ResumeRefused)
    if stored.get("mode") != "execute":
        raise ResumeRefused("the receipt is not from an execute run")
    if stored.get("result") in SUCCESS_RESULTS:
        raise ResumeRefused("the recorded run finished; there is nothing to resume")
    if stored.get("source_revision") is None or stored["source_revision"] != plan.source_revision:
        raise ResumeRefused("the receipt's target commit differs from the plan's source_revision")
    if stored.get("package_version") != package_version():
        raise ResumeRefused("the receipt was written by a different installed release")
    point = _resume_point(
        plan, stored.get("failed_step"), (stored.get("resume") or {}).get("from_step")
    )
    if point not in resumable:
        raise ResumeRefused(
            f"the recorded run failed at {stored.get('failed_step')!r}, which is not resumable "
            "(nothing after the migrate was reached): run the full upgrade again"
        )
    if from_step != point:
        steps = plan_steps(plan)
        if steps.index(from_step) < steps.index(point):
            why = "is a step the recorded run already passed"
        else:
            why = "would skip the step the recorded run failed at"
        raise ResumeRefused(
            f"{from_step!r} {why}; the recorded run failed at {stored.get('failed_step')!r}, "
            f"resume from {point!r}"
        )
    backup = stored.get("backup")
    if not isinstance(backup, dict) or not isinstance(backup.get("name"), str):
        raise ResumeRefused("the receipt records no backup")
    if not _BACKUP_NAME.match(backup["name"]):
        raise ResumeRefused("the receipt's backup name is not one this command writes")
    recorded = stored.get("schema_version") or {}
    now_schema = deploy_state.check_schema(Path(plan.state_dir))
    current = now_schema.detail.get("current")
    if (
        now_schema.status != "ok"
        or recorded.get("after") is None
        or recorded.get("after") != current
        or current != LATEST_SCHEMA_VERSION
    ):
        raise ResumeRefused(
            "the stored schema does not match the receipt (recorded after the migrate: "
            f"{recorded.get('after')}, now: {current}, latest: {LATEST_SCHEMA_VERSION})"
        )
    for index, extra in enumerate(plan.extra_state_dirs):
        if deploy_state.check_schema(Path(extra)).status != "ok":
            raise ResumeRefused(f"extra state directory {index} is not at the latest schema")
    if _already_resumed(Path(plan.receipt_dir), stored["receipt_sha256"]):
        raise ResumeRefused(
            "this receipt was already resumed; resume from the latest receipt of that resume "
            "(or run the full upgrade again)"
        )
    # Every service the resume will restart (or, at config-fixes/install-venvs, rewrite the
    # configs and venvs of) must be stopped: the resume runs no lease or executing-Salad guard,
    # so it never restarts a stoppable service someone started by hand after the halt.
    # An agent host answers for itself: the control plane its check asks may rightly be up. It
    # must be known to be stopped, so an unreadable, stopping or starting unit refuses.
    inspector = inspector or Inspector()
    agent_hosts = AgentHosts(plan, inspector)
    for service in _restarted_by(plan, point):
        if not service.stop_argv:
            continue
        stopped = agent_hosts.stopped(service)
        if stopped is not None and not stopped[0]:
            raise ResumeRefused(
                f"service {service.name} is not known to be stopped ({stopped[1]}); a resume at "
                f"{point} restarts it and needs it stopped (stop it and wait until systemctl "
                "shows it inactive or failed, or run the full upgrade with its guards)"
            )
        if stopped is None and probe(service.health)[0]:
            raise ResumeRefused(
                f"service {service.name} reports healthy; a resume at {point} restarts it and "
                "needs it stopped (stop it first, or run the full upgrade with its guards)"
            )
    reuse = None
    if point == "config-fixes":
        copies = Path(plan.backup_dir) / (backup["name"] + "-configs")
        if isinstance(backup.get("config_backups"), list):
            reuse = backup["config_backups"]
        elif copies.exists() or copies.is_symlink():
            # The copy of the originals started but was not recorded: they may be partial.
            raise ResumeRefused(
                "the config copies of the recorded run are incomplete; restore from the backup "
                "or run the full upgrade again"
            )

    effects = _Effects(runner, probe, sleep, clock, inspector, agent_hosts)
    run = _Run(plan, True, clock, keep_auto_backups)
    began = clock()
    run.document["resume"] = {
        "resumed_at": _stamp(datetime.fromtimestamp(resumed_at, UTC)),
        "from_step": from_step,
        "receipt_sha256": stored["receipt_sha256"],
        "receipt_started_at": stored.get("started_at"),
        "receipt_failed_step": stored.get("failed_step"),
        "steps_before": "completed by the recorded run",
    }
    run.document["backup"] = dict(backup)
    run.document["schema_version"] = {
        "before": recorded.get("before"),
        "latest": LATEST_SCHEMA_VERSION,
        "after": current,
    }
    health_before = stored.get("pre_deploy_health")
    run.document["pre_deploy_health"] = health_before
    tolerated = tolerated_failures(plan, health_before, never=agent_hosts.names)
    _findings, blocking = preflight(
        plan, smoke=False, startup=point not in {"config-fixes", "install-venvs"}
    )
    blocking.extend(main_only_refusals(plan))
    blocking.extend(_release_link_refusals(plan))
    blocking.extend(_carry_forward(run, plan, point, stored, effects.inspector))
    try:
        deploy_check.require_writable_directory(Path(plan.receipt_dir), "receipt directory")
    except ValueError as error:
        blocking.append(f"plan.receipt_dir ({error})")
    run.document["preflight"] = {"blocking": blocking}
    run.step(
        "resume-check",
        not blocking,
        "blocked by: " + ", ".join(blocking)
        if blocking
        else f"resuming at {from_step}; earlier steps were completed by the recorded run",
        began,
    )
    if blocking:
        return run.finish()
    return _continue_from(
        run,
        plan,
        from_step,
        effects,
        backup_name=backup["name"],
        tolerated=tolerated,
        reuse_config_backups=reuse,
        resumed_not_before=resumed_at,
    )


def _restarted_by(plan: Any, point: str) -> list[Any]:
    """The plan services a resume at ``point`` restarts (all of them before the start)."""
    services = list(plan.services)
    if point in _BEFORE_START:
        return services
    if ":" not in point:
        return []  # verify-services and smoke restart nothing
    kind, name = point.split(":", 1)
    first = [s.name for s in services].index(name)
    return services[first + (1 if kind == "health" else 0) :]


def _already_resumed(receipt_dir: Path, digest: str) -> bool:
    """True when a deploy receipt in ``receipt_dir`` records a resume of the receipt with
    ``digest`` that got past its resume check (a blocked resume changed nothing and may be
    retried). An unreadable deploy receipt refuses: it could be that resume (fail closed)."""
    for path in sorted(receipt_dir.glob("deploy-*.json")):
        try:
            document = json.loads(path.read_bytes())
        except (OSError, ValueError):
            raise ResumeRefused(
                "a deploy receipt in the receipt directory cannot be read, so an earlier resume "
                "of this receipt cannot be ruled out"
            ) from None
        if not isinstance(document, dict) or document.get("schema") != RECEIPT_SCHEMA:
            continue
        resume = document.get("resume")
        if (
            isinstance(resume, dict)
            and resume.get("receipt_sha256") == digest
            and document.get("failed_step") != "resume-check"
        ):
            return True
    return False


def _verify_backup(made: dict[str, Any], output: Path) -> None:
    """A snapshot backup must exist and match its recorded digest before anything is migrated."""
    if not output.is_dir():
        raise ValueError("The backup was not created.")
    if made.get("kind") == CHECKPOINT_KIND:  # a record, not a copy: there is no snapshot file
        if json.loads((output / CHECKPOINT_MANIFEST).read_bytes()) != made:
            raise ValueError("The checkpoint does not match its record.")
        return
    digest = made.get("sha256")
    snapshot = output / SNAPSHOT_NAME
    if digest is not None:
        actual, _length = _hash_file(snapshot)
        if actual != digest:
            raise ValueError("The backup does not match its digest.")
    elif not snapshot.is_file() or snapshot.stat().st_size == 0:
        raise ValueError("The backup holds no snapshot file.")


def _fsync_backup(output: Path) -> None:
    """Put a finished backup on disk before the database it protects changes: its snapshot, its
    manifest, its directory and the directory that names it. The writers already sync what they
    write; this is the one place that covers every kind of backup."""
    for name in (SNAPSHOT_NAME, SNAPSHOT_MANIFEST, recovery.BACKUP_MANIFEST, CHECKPOINT_MANIFEST):
        if (output / name).exists():
            fsync_file(output / name)
    _fsync_directory(output)
    _fsync_directory(output.parent)


_TRACE_ORDER = ("preflight", "after_stop", "backup_snapshot", "before_migrate")
_WINDOWS = {
    ("preflight", "after_stop"): "while the services were being stopped",
    ("after_stop", "backup_snapshot"): "during the backup step",
    ("backup_snapshot", "before_migrate"): "between the backup and the migrate step",
    ("preflight", "backup_snapshot"): "before the backup was taken",
    ("preflight", "before_migrate"): "before the migrate step began",
}


def _migrate_detail(run: Any, trace: dict[str, Any], receipt: Any, after: Any) -> str:
    """What the migrate step did, in words, and whether something else changed the schema first.

    The step's own work is known: it applied a migration (a receipt exists) or it found nothing
    to do. If the stored version had already moved when the step began, the receipt says so and
    names the window, instead of crediting this step or hiding the change."""
    seen = [(key, trace.get(key)) for key in _TRACE_ORDER if trace.get(key) is not None]
    first = seen[0] if seen else None
    moved = next(
        ((a, b) for (a, va), (b, vb) in zip(seen, seen[1:], strict=False) if va != vb), None
    )
    current = after.detail.get("current")
    if receipt is not None:
        return (
            f"migrated schema v{receipt.get('schema_before')} to v{receipt.get('schema_after')}"
            " in this step"
        )
    if moved is not None and first is not None:
        window = _WINDOWS.get(moved, "between two steps")
        run.document["early_migration"] = {
            "from": first[1],
            "to": trace.get(moved[1]),
            "changed": window,
            "changed_between": list(moved),
            "backup_schema_version": trace.get("backup_snapshot"),
        }
        held = "the backup holds" if trace.get("backup_snapshot") == current else "the backup was"
        note = (
            f"not migrated by this step: the schema moved from v{first[1]} to v{current} {window}"
            f" ({held} schema v{trace.get('backup_snapshot')})"
        )
        run.document["warnings"] = [*run.document.get("warnings", []), note]
        return note
    return f"nothing to migrate: the schema was already v{current} when the run began"


def _planned(plan: Any, findings: list[deploy_check.Finding], inspector: Inspector) -> list[str]:
    """What an execute run would do, from what the preflight found; nothing is changed."""
    steps = []
    if plan.focused_tests:
        steps.append(
            f"run the focused tests for the upgrade range (jobs {plan.focused_tests_jobs}) "
            "before any service is stopped"
        )
    stoppable = [s.name for s in reversed(list(plan.services)) if s.stop_argv]
    if stoppable:
        steps.append("stop: " + ", ".join(stoppable))
    unstopped = _not_stopped(plan)
    if unstopped:
        unsafe = _unsafe_unstopped(plan)
        steps.append(
            "NOT stopped (no stop_argv): "
            + ", ".join(unstopped)
            + ("; execute refuses until a stop_argv is set" if unsafe else "; declared read-only")
        )
    steps.append(
        "backup to the plan's backup directory"
        + ("" if plan.max_backup_bytes is None else f" (capped at {plan.max_backup_bytes} bytes)")
    )
    schema = _schema(findings)
    if schema.get("current") != schema.get("latest"):
        steps.append(f"migrate schema {schema.get('current')} -> {schema.get('latest')}")
    if any(i.fix is not None and i.fix.fix_id == "drop_removed_keys" for i in findings):
        steps.append("after the migrate: drop removed config keys (receipted; originals kept)")
    for venv in plan.venvs:
        steps.append(
            f"after the stop: reinstall the release into the service venv {venv} "
            "(version read back and recorded) with the optional packages it already has"
            + (
                f", and install {', '.join(sorted(plan.install_optional_packages))}"
                if plan.install_optional_packages
                else ""
            )
        )
    manifest = deploy_upgrade_services.agent_manifest_path(plan, inspector)
    if manifest is not None:
        steps.append(f"before the start: regenerate the agent host's manifest {manifest}")
    if plan.release_link is not None:
        steps.append(
            f"before the start: leave the release link {plan.release_link.link}, already at "
            f"{plan.release_link.target}"
            if deploy_release_link.points_at_target(plan.release_link)
            else f"before the start: switch the release link {plan.release_link.link} from "
            f"{deploy_release_link.current_target(plan.release_link) or 'nothing'} to "
            f"{plan.release_link.target}"
        )
    if _refreshes_pin(plan):
        # Whatever the preflight found: it compared the pin with the source installed before.
        steps.append(
            "before the start: pin executor source_revision to the installed source, measured "
            + ("after the install in the service venv" if plan.venvs else "then")
            + " (receipted; originals kept)"
        )
    steps.append("start in order, waiting for health: " + ", ".join(s.name for s in plan.services))
    if managed(plan):
        steps.append("verify that every service process started after the installed code")
    steps.append("smoke: deploy check ready" + (", CPU smoke" if plan.smoke_cpu else ""))
    steps.append("write the deploy receipt")
    return steps


def write_receipt(plan: Any, document: dict[str, Any]) -> Path:
    """Write the receipt to the plan's receipt directory (owner-only); returns its path."""
    receipt_dir = Path(plan.receipt_dir)
    if not receipt_dir.is_dir():
        raise ValueError("The receipt directory must exist.")
    body = json.dumps(document, sort_keys=True)
    digest = deploy_check.sha256_hex(body.encode())
    stamp = document["started_at"].replace(":", "").replace("-", "")
    path = receipt_dir / f"deploy-{stamp}-{digest[:12]}.json"
    deploy_check.write_private_json(path, {**document, "receipt_sha256": digest})
    return path


# -- rollback ---------------------------------------------------------------------------------

ROLLBACK_SCHEMA = "tessera.deploy-rollback-receipt.v1"
_BACKUP_NAME = re.compile(r"^backup-\d{8}T\d{6}Z$")
PRE_ROLLBACK_SUFFIX = ".pre-rollback"


class RollbackRefused(ValueError):
    """The rollback was refused before anything changed; the message names no path or value."""


def _load_deploy_receipt(path: Path) -> dict[str, Any]:
    document = _verified_receipt(path, RollbackRefused)
    if document.get("mode") != "execute" or not isinstance(document.get("backup"), dict):
        raise RollbackRefused("the receipt records no backup to roll back to")
    return document


def _database_in_use(database: Path) -> bool:
    try:
        connection = sqlite3.connect(database, timeout=0.5, isolation_level=None)
    except sqlite3.Error:
        return True
    try:
        connection.execute("BEGIN EXCLUSIVE")
        connection.execute("ROLLBACK")
        return False
    except sqlite3.Error:
        return True
    finally:
        connection.close()


def rollback(
    plan: Any,
    receipt_path: Path,
    *,
    probe: Callable[..., tuple[bool, str]] = deploy_services.probe_health,
) -> dict[str, Any]:
    """Put the pre-migration snapshot a deploy receipt names back as the database.

    Refuses (changing nothing) unless: the receipt's own digest verifies, it names a
    pre-migration snapshot under the plan's backup directory whose digest matches both the
    receipt and the snapshot manifest, no plan service reports healthy and the database is not
    locked. The replaced database is kept beside the state as ``<database>.pre-rollback``. The
    config files the upgrade rewrote are restored from their copies when their digests match.
    Writes its own receipt; returns the document."""
    document = _load_deploy_receipt(receipt_path)
    backup = document["backup"]
    if backup.get("kind") != "pre-migration-snapshot":
        raise RollbackRefused("only a pre-migration snapshot is rolled back here; use `restore`")
    name = backup.get("name")
    if not isinstance(name, str) or not _BACKUP_NAME.match(name):
        raise RollbackRefused("the receipt's backup name is not valid")
    directory = Path(plan.backup_dir) / name
    snapshot = directory / SNAPSHOT_NAME
    try:
        digest, _size = _hash_file(snapshot)
        manifest = json.loads((directory / SNAPSHOT_MANIFEST).read_bytes())
    except (OSError, ValueError):
        raise RollbackRefused("the snapshot or its manifest cannot be read") from None
    if not (digest == backup.get("sha256") == manifest.get("sha256")):
        raise RollbackRefused("the snapshot digest does not match the receipt")
    for service in plan.services:
        if probe(service.health)[0]:
            raise RollbackRefused("a service reports healthy; stop the services first")
    state_dir = Path(plan.state_dir)
    database = state_dir / DATABASE_NAME
    aside = state_dir / (DATABASE_NAME + PRE_ROLLBACK_SUFFIX)
    if aside.exists() or aside.is_symlink():
        raise RollbackRefused("a previous rollback copy exists; move it away first")
    if database.exists() and _database_in_use(database):
        raise RollbackRefused("the database is locked by another process")
    require = deploy_check.require_writable_directory
    try:
        require(Path(plan.receipt_dir), "receipt directory")
    except ValueError:
        raise RollbackRefused("the receipt directory is not writable") from None

    staged = state_dir / (DATABASE_NAME + ".rollback-new")
    staged.unlink(missing_ok=True)
    try:
        # Copied in bounded chunks, and the copy is re-hashed: what is put in place is what was
        # verified, even if the snapshot file changed between the check and the copy.
        if _copy_private(snapshot, staged) != digest:
            raise RollbackRefused("the snapshot digest does not match the receipt")
    except _CopyWriteError:
        staged.unlink(missing_ok=True)
        raise RollbackRefused(
            "the snapshot could not be copied back; check free space and permissions"
        ) from None
    except OSError:
        staged.unlink(missing_ok=True)
        raise RollbackRefused("the snapshot or its manifest cannot be read") from None
    except RollbackRefused:
        staged.unlink(missing_ok=True)
        raise
    if database.exists():
        os.replace(database, aside)
    for suffix in ("-wal", "-shm"):
        sidecar = state_dir / (DATABASE_NAME + suffix)
        if sidecar.exists():
            sidecar.unlink()
    os.replace(staged, database)

    restored_configs = []
    not_restored = []
    paths = _config_paths(plan)
    copies = Path(plan.backup_dir) / (name + "-configs")
    for row in backup.get("config_backups") or []:
        index = row.get("index")
        if not isinstance(index, int) or not 0 <= index < len(paths):
            continue
        tmp = paths[index].with_name(paths[index].name + ".rollback-new")
        tmp.unlink(missing_ok=True)
        try:
            copied = _copy_private(copies / f"config-{index}.json", tmp)
        except OSError:
            tmp.unlink(missing_ok=True)
            not_restored.append(index)
            continue
        if copied != row.get("sha256"):
            tmp.unlink(missing_ok=True)
            not_restored.append(index)
            continue
        os.replace(tmp, paths[index])
        restored_configs.append(index)

    result = {
        "schema": ROLLBACK_SCHEMA,
        "result": "ok",
        "deploy_receipt_sha256": document["receipt_sha256"],
        "backup": {"name": name, "sha256": digest, "schema_version": backup.get("schema_version")},
        "configs_restored": restored_configs,
        "configs_not_restored": not_restored,
        "replaced_database_kept_as": DATABASE_NAME + PRE_ROLLBACK_SUFFIX,
        "started_at": _stamp(datetime.now(UTC)),
        "note": "services were not started; start the release that wrote the snapshot",
    }
    body = json.dumps(result, sort_keys=True)
    sha = deploy_check.sha256_hex(body.encode())
    out = (
        Path(plan.receipt_dir)
        / f"rollback-{result['started_at'].replace(':', '').replace('-', '')}-{sha[:12]}.json"
    )
    deploy_check.write_private_json(out, {**result, "receipt_sha256": sha})
    result["receipt_sha256"] = sha
    return result

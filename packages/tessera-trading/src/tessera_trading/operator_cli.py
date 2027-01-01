"""Read-only operator diagnostics for the Trading module.

``python -m tessera_trading.operator_cli {status,doctor,readiness} [--json] [--state-dir PATH]``

* ``status`` summarizes the installation and, with a state directory, the instance.
* ``doctor`` lists every check with a remediation for each one that is not ``ok``.
* ``readiness`` groups the checks into stages and says whether dry-run/paper research can start.

Nothing here authorizes, places or simulates an order, and live or broker trading is out of
scope. The commands use no network and start no process. They never write to the state
directory: the database is opened read-only with ``PRAGMA query_only``, and a write-ahead-log
database is opened so that SQLite does not create its ``-wal``/``-shm`` files. The whole read is
one read transaction. It holds SQLite's shared read lock, so a commit in rollback-journal mode
waits for it to end, except for a cleanly closed write-ahead-log database, which is read without
locks. A control plane that stops during a locked read leaves its own ``-wal``/``-shm`` files in
place for its next start. Without POSIX file locks (``fcntl``) only SQLite's own locks apply, and
a journal-mode change or a stop during the open can still make SQLite create or delete those files.

The output holds statuses, versions, booleans, counts and fixed codes. It never holds a config,
a plan, a file's contents, an exception's message, an environment variable's value or a path.

The state directory is ``--state-dir``, else ``$TESSERA_STATE_DIR``. With neither, the instance
checks are ``skip``; the current directory is never assumed to be an instance.

Exit codes: 2 for a usage error, otherwise

* ``status``: 1 only when a state directory was named and its database cannot be read, else 0;
* ``doctor``: 1 when any check is ``fail``, else 0 (``warn`` and ``skip`` do not count);
* ``readiness``: 0 when every stage is ready, else 1.

``python -m`` imports the ``tessera_trading`` package first, and that needs ``tessera-control``.
Where core is missing or broken, run this file by its path instead to get the report.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import os
import re
import sqlite3
import stat
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

try:
    import fcntl
except ImportError:  # not a POSIX system
    fcntl = None  # type: ignore[assignment]

MIN_PYTHON = (3, 11)
MODULE_ID = "tessera.trading"
DATABASE_NAME = "tessera.sqlite3"
STATE_DIR_ENV = "TESSERA_STATE_DIR"
CATALOG_FILE = "distributions.json"
DATA_FILES = ("example_experiment.json", "experiment.schema.json", CATALOG_FILE)
SQLITE_TIMEOUT_SECONDS = 1.0
_RETRY_SECONDS = 0.01

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
STATUSES = (OK, WARN, FAIL, SKIP)
READY, NOT_READY = "ready_for_dry_run", "not_ready"
NOTICE = (
    "Read-only diagnostics for dry-run/paper research. This authorizes nothing live; "
    "live and broker trading are out of scope."
)

# A failure of one of these means the named instance cannot be read at all.
HARD_FAILURES = frozenset({"state_dir", "database_file", "database_readable"})
# Readiness stages in order. A stage is ready only when every check in it is ``ok``.
STAGES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("package_installed", ("python_version", "trading_package", "trading_data_files")),
    ("core_compatible", ("core_package", "module_discovery", "plugins_switch")),
    ("instance_readable", ("state_dir", "database_file", "database_readable")),
    ("schema_current", ("schema_version",)),
    ("module_enabled", ("module_enabled", "module_activation")),
    ("plan_configured", ("config_mode",)),
)

_SQLITE_MAGIC = b"SQLite format 3\x00"
_WAL_FORMAT = 2  # header bytes 18 and 19 of a write-ahead-log database
# The bytes of the database file that SQLite locks: a reader shares them, and a connection needs
# them exclusively to delete the side files or to change the journal mode.
_SHARED_FIRST, _SHARED_SIZE = 0x40000002, 510
_CODE = re.compile(r"[a-z][a-z0-9_:]{0,127}")
_SKIP_HINT = f"Pass --state-dir PATH (or set {STATE_DIR_ENV}) to check an instance."
_MIGRATE_HINT = "Back up the state directory, then run `tessera migrate --state-dir PATH`."


@dataclass(frozen=True)
class Check:
    id: str
    status: str
    summary: str
    remediation: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "id": self.id,
            "status": self.status,
            "summary": self.summary,
            "remediation": self.remediation,
        }


@dataclass
class Diagnosis:
    """The checks in a fixed order, and the few facts ``status`` shows."""

    checks: list[Check] = field(default_factory=list)
    facts: dict[str, Any] = field(
        default_factory=lambda: {
            "trading_version": None,
            "core_version": None,
            "plugins_switched_off": None,
            "schema_version": None,
            "expected_schema_version": None,
            "module_state": "unknown",
            "config_mode": "unknown",
        }
    )


class DatabaseProblem(Exception):
    """An instance database that cannot be read, as a fixed summary and hint."""

    def __init__(self, summary: str, remediation: str) -> None:
        super().__init__(summary)
        self.summary = summary
        self.remediation = remediation


class DatabaseChanged(DatabaseProblem):
    """A problem that another process may have caused during the read: worth one more try."""


# -- installation ---------------------------------------------------------------------------


def _dist_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _python_check() -> Check:
    found = ".".join(str(part) for part in sys.version_info[:3])
    wanted = ".".join(str(part) for part in MIN_PYTHON)
    if tuple(sys.version_info[:2]) >= MIN_PYTHON:
        return Check("python_version", OK, f"Python {found}")
    return Check(
        "python_version",
        FAIL,
        f"Python {found} is older than {wanted}",
        f"Create the environment with Python {wanted} or newer.",
    )


def _package_check(check_id: str, module: str, dist: str, version: str | None) -> Check:
    try:
        importlib.import_module(module)
    except Exception as error:  # noqa: BLE001 - a broken install is a finding, not a crash
        return Check(
            check_id,
            FAIL,
            f"{module} cannot be imported ({type(error).__name__})",
            f"Install {dist} and its dependencies in this environment.",
        )
    if version is None:
        return Check(
            check_id,
            WARN,
            f"{module} imports, but {dist} has no installed distribution metadata",
            f"Install {dist} with pip; a bare source path is not an installation.",
        )
    return Check(check_id, OK, f"{dist} {version}")


def _data_files_check(directory: Path | None = None) -> Check:
    root = Path(__file__).parent if directory is None else directory
    bad = []
    for name in DATA_FILES:
        try:
            json.loads((root / name).read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            bad.append(name)
    if bad:
        return Check(
            "trading_data_files",
            FAIL,
            f"missing or not valid JSON: {', '.join(bad)}",
            "Reinstall tessera-trading.",
        )
    return Check("trading_data_files", OK, f"{len(DATA_FILES)} packaged JSON files parse")


def _discovery_check() -> tuple[Check, dict[str, Any] | None]:
    """Whether core discovers the module, and core's own record of it."""
    try:
        from tessera_control.research_modules import installed_module

        item = installed_module(MODULE_ID)
    except Exception as error:  # noqa: BLE001 - core missing or broken
        return (
            Check(
                "module_discovery",
                FAIL,
                f"core module discovery is unavailable ({type(error).__name__})",
                "Fix the core_package check first.",
            ),
            None,
        )
    if item is None:
        return (
            Check(
                "module_discovery",
                FAIL,
                f"core does not discover {MODULE_ID}, or it fails to load",
                "Reinstall tessera-trading with pip so its entry point is registered.",
            ),
            None,
        )
    return Check("module_discovery", OK, f"core discovers {MODULE_ID}"), item


def _plugins_check() -> tuple[Check, bool | None]:
    try:
        from tessera_control.trading_plugins import plugins_disabled

        off = plugins_disabled()
    except Exception as error:  # noqa: BLE001 - core missing or broken
        return (
            Check(
                "plugins_switch",
                SKIP,
                f"core cannot be asked ({type(error).__name__})",
                "Fix the core_package check first.",
            ),
            None,
        )
    if off:
        return (
            Check(
                "plugins_switch",
                WARN,
                "TESSERA_TRADING_PLUGINS switches every Trading plugin off in this environment",
                "Unset TESSERA_TRADING_PLUGINS and restart the control plane.",
            ),
            True,
        )
    return Check("plugins_switch", OK, "Trading plugins are not switched off here"), False


def _expected_schema() -> int | None:
    """The schema the installed core needs, from core itself. None when core cannot say."""
    try:
        from tessera_control.migrations import LATEST_SCHEMA_VERSION
    except Exception:  # noqa: BLE001 - core missing or broken; the schema check says so
        return None
    return LATEST_SCHEMA_VERSION


def _optional_check(check_id: str, dist: str) -> Check:
    version = _dist_version(dist)
    if version is not None:
        return Check(check_id, OK, f"{dist} {version} (optional)")
    return Check(
        check_id, SKIP, f"{dist} is not installed (optional)", f"Install {dist} only if needed."
    )


def _optional_checks(directory: Path | None = None) -> list[Check]:
    """One check per distribution the packaged catalog gives an ``operator_check`` id. None when
    the catalog cannot be read: ``trading_data_files`` reports that."""
    root = Path(__file__).parent if directory is None else directory
    try:
        catalog = json.loads((root / CATALOG_FILE).read_text(encoding="utf-8"))
        listed = [
            (item["operator_check"], item["name"])
            for item in catalog["distributions"]
            if "operator_check" in item
        ]
    except (OSError, ValueError, RecursionError, KeyError, TypeError):
        return []
    return [_optional_check(check_id, dist) for check_id, dist in listed]


# -- instance database ----------------------------------------------------------------------


def _size(path: str) -> int | None:
    try:
        return os.stat(path).st_size
    except FileNotFoundError:
        return None


def _header(handle: BinaryIO) -> bytes:
    handle.seek(0)
    return handle.read(20)


def _has_side_files(real: str) -> bool:
    return _size(real + "-wal") is not None and _size(real + "-shm") is not None


def _database_uri(real: str, header: bytes) -> str:
    """A read-only URI that also keeps SQLite from creating files beside the database.

    ``mode=ro`` alone creates ``-wal`` and ``-shm`` for a write-ahead-log database. With both
    present, ``readonly_shm`` uses them as they are; without them it would create an empty
    ``-wal``, so ``_open_read_only`` keeps them from being deleted. With no log content the file
    is complete by itself and is read as ``immutable``. A log without its index can only be read
    by recovering it, which writes, so that case is refused.
    """
    if header and not header.startswith(_SQLITE_MAGIC):
        raise DatabaseProblem(
            f"{DATABASE_NAME} is not a SQLite database",
            "Check that --state-dir names a Tessera state directory, or restore a backup.",
        )
    uri = Path(real).as_uri() + "?mode=ro"
    if _WAL_FORMAT not in header[18:20]:
        return uri
    if _has_side_files(real):
        return uri + "&readonly_shm=1"
    log = _size(real + "-wal")
    if log is not None and log > 0:
        raise DatabaseProblem(
            "the database was not closed cleanly and needs recovery, which would write to it",
            "Start the control plane, or run `tessera db checkpoint --state-dir PATH` while it "
            "is stopped, then retry.",
        )
    return uri + "&immutable=1"


def _primary_code(error: BaseException) -> int | None:
    """SQLite's result code without the extended part; None when SQLite did not raise it."""
    code = getattr(error, "sqlite_errorcode", None)
    return None if code is None else code & 0xFF


def _is_corrupt(error: BaseException) -> bool:
    return _primary_code(error) in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT)


def _is_busy(error: BaseException) -> bool:
    return _primary_code(error) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _locked_problem() -> DatabaseProblem:
    return DatabaseProblem(
        "the database is locked by another process", "Retry when the control plane is idle."
    )


def _sqlite_problem(error: sqlite3.Error) -> DatabaseProblem:
    if _is_busy(error):
        return _locked_problem()
    if _is_corrupt(error):
        return DatabaseProblem(
            "the database is corrupt or is not a SQLite database",
            "Run again with the control plane stopped; if it persists, restore a verified backup.",
        )
    if _primary_code(error) == sqlite3.SQLITE_READONLY:
        return DatabaseProblem(
            "the database needs recovery, which a read-only open cannot do",
            "Start the control plane so it recovers the database, then retry.",
        )
    return DatabaseProblem(
        f"the database cannot be read ({getattr(error, 'sqlite_errorname', 'SQLITE_ERROR')})",
        "Check the file's permissions and that the state directory belongs to this release.",
    )


def _lock_shared(handle: BinaryIO, deadline: float) -> None:
    """Take SQLite's shared lock on the database file, to cover the open.

    While it is held, no other process can delete the side files or change the journal mode. It
    lasts only until this process closes any handle of the file or SQLite ends a transaction on
    it: POSIX locks belong to the process, and SQLite then unlocks the whole file. So
    ``_open_read_only`` opens the file only once more, through SQLite, and at once starts the read
    transaction that holds the lock from there on.
    """
    if fcntl is None:
        return
    while True:
        try:
            fcntl.lockf(handle, fcntl.LOCK_SH | fcntl.LOCK_NB, _SHARED_SIZE, _SHARED_FIRST)
            return
        except (BlockingIOError, PermissionError):  # held by another process
            if time.monotonic() >= deadline:
                raise _locked_problem() from None
        except OSError:  # such as ENOLCK
            raise DatabaseProblem(
                "file locking is unavailable on this filesystem",
                "Run on the host that stores the state directory, on a filesystem that supports "
                "POSIX file locks.",
            ) from None
        time.sleep(_RETRY_SECONDS)


def _begin_read(connection: sqlite3.Connection) -> None:
    """Start the one read transaction, without waiting for a lock (the timeout is still 0)."""
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.execute("BEGIN")
    connection.execute("SELECT 1 FROM sqlite_schema").fetchone()  # BEGIN alone takes no lock
    connection.execute(f"PRAGMA busy_timeout = {int(SQLITE_TIMEOUT_SECONDS * 1000)}")


@contextmanager
def _open_read_only(database: Path) -> Iterator[sqlite3.Connection]:
    """A read-only connection inside one read transaction: a single consistent snapshot, except
    that an ``immutable`` read takes no lock and can be disturbed by a writer that starts.

    Do not use it in a process that already has this database open, such as the control plane:
    closing the handles here releases every POSIX lock that process holds on the file.
    """
    real = os.path.realpath(database)  # SQLite keeps the side files beside the real file
    deadline = time.monotonic() + SQLITE_TIMEOUT_SECONDS
    while True:
        with open(real, "rb", buffering=0) as handle:
            uri = _database_uri(real, _header(handle))
            immutable = uri.endswith("&immutable=1")  # never creates a file, and takes no lock
            if not immutable:
                _lock_shared(handle, deadline)
                # What the URI was chosen for may have changed before the lock was held.
                if uri.endswith("&readonly_shm=1"):
                    unchanged = _has_side_files(real)
                else:
                    unchanged = _WAL_FORMAT not in _header(handle)[18:20]
                if not unchanged:
                    raise DatabaseChanged(
                        "the database's side files changed while it was being opened",
                        "Run the command again.",
                    )
            connection = sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)
            try:
                try:
                    _begin_read(connection)
                except sqlite3.Error as error:
                    # A committing writer waits for the lock held here, and SQLite's first read
                    # waits for that writer. So let go of everything, then try again.
                    if not _is_busy(error) or time.monotonic() >= deadline:
                        raise
                else:
                    yield connection
                    return
            except sqlite3.Error as error:
                if immutable and _is_corrupt(error):
                    # Without locks, a control plane that starts writing looks like corruption.
                    problem = _sqlite_problem(error)
                    raise DatabaseChanged(problem.summary, problem.remediation) from error
                raise
            finally:
                try:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                finally:
                    connection.close()
        time.sleep(_RETRY_SECONDS)


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def _schema_version(connection: sqlite3.Connection) -> int | None:
    """The version core records in ``schema_meta``. Core leaves this database's
    ``PRAGMA user_version`` at 0, so that says nothing about the schema."""
    if not _has_table(connection, "schema_meta"):
        return None
    try:
        row = connection.execute(
            "SELECT schema_version FROM schema_meta WHERE singleton = 1"
        ).fetchone()
    except sqlite3.OperationalError as error:
        # Another application's table without these columns. A lock or an I/O error is also an
        # OperationalError, and says nothing about the schema.
        if _primary_code(error) != sqlite3.SQLITE_ERROR:
            raise
        return None
    return row[0] if row is not None and isinstance(row[0], int) else None


def _schema_check(version: int | None, expected: int | None) -> Check:
    if expected is None:
        found = "no Tessera schema" if version is None else f"schema {version}"
        return Check(
            "schema_version",
            FAIL,
            f"the database records {found}, and core cannot say which one it needs",
            "Fix the core_package and module_discovery checks first, or reinstall tessera-control.",
        )
    if version is None:
        return Check(
            "schema_version",
            FAIL,
            f"the database records no Tessera schema, this release needs {expected}",
            "Check that --state-dir names a Tessera state directory.",
        )
    if version == expected:
        return Check("schema_version", OK, f"database schema {version}")
    if version > expected:
        hint = "Use the Tessera release that wrote this database; do not downgrade it."
    else:
        hint = _MIGRATE_HINT
    return Check(
        "schema_version",
        FAIL,
        f"database schema {version}, this release needs {expected}",
        hint,
    )


def _config_mode(config: Any) -> str:
    """``data_only``, ``locked_plan_ref`` or ``none``; ``invalid`` for anything else."""
    if config is None or config == {}:
        return "none"
    if config == {"mode": "data_only"}:
        return "data_only"
    if isinstance(config, dict) and set(config) == {"experiment_ref"}:
        ref = config["experiment_ref"]
        if isinstance(ref, str) and re.fullmatch(r"rexp_[0-9a-f]{32}@[0-9a-f]{64}", ref):
            return "locked_plan_ref"
    return "invalid"


def _config_check(mode: str) -> Check:
    if mode == "locked_plan_ref":
        return Check("config_mode", OK, "config names a locked plan")
    if mode == "data_only":
        return Check(
            "config_mode",
            WARN,
            "config is data_only: data can be loaded, but nothing that reads a plan can run",
            "Lock a plan, then configure the module with its experiment_ref and approve it.",
        )
    summary = "no config is set" if mode == "none" else "config is not a valid module config"
    return Check(
        "config_mode",
        FAIL,
        summary,
        "Configure the module with a locked plan's experiment_ref (or mode data_only) "
        "and approve it.",
    )


def _activation_check(
    item: dict[str, Any] | None, row: sqlite3.Row, config: Any, connection: sqlite3.Connection
) -> Check:
    """Core's own answer to whether the enabled row can activate with this installation."""
    if item is None:
        return Check(
            "module_activation",
            SKIP,
            "not checked: core does not discover the module",
            "Fix the module_discovery check first.",
        )
    try:
        from tessera_control.research_modules import activation_problem

        problem = activation_problem(item, {**dict(row), "config": config}, connection)
    except Exception as error:  # noqa: BLE001 - the module's own hook runs here
        if _primary_code(error) not in (None, sqlite3.SQLITE_ERROR):
            raise  # a lock, I/O error or corruption: about the database, not the module
        problem = f"check_failed_{type(error).__name__.lower()}"
    if problem is None:
        return Check("module_activation", OK, "the enabled module can activate")
    code = problem if _CODE.fullmatch(problem) else "refused"
    if code == "digest_mismatch":
        # The module is still enabled, so core refuses a new enable (module_already_enabled).
        hint = (
            "The installed package differs from the approved one: propose "
            f"POST /modules/{MODULE_ID}/configure with the same config, then approve it."
        )
    else:
        hint = "Correct the module config or its locked plan, then propose and approve it again."
    return Check("module_activation", FAIL, f"the enabled module cannot activate ({code})", hint)


def _module_checks(
    connection: sqlite3.Connection, item: dict[str, Any] | None, facts: dict[str, Any]
) -> Iterator[Check]:
    if not _has_table(connection, "research_module_state"):
        yield Check(
            "module_enabled", FAIL, "the database has no research-module state", _MIGRATE_HINT
        )
        yield from _skipped(("module_activation", "config_mode"), "no module state to read")
        return
    row = connection.execute(
        "SELECT module_id, enabled, module_version, module_digest, config_json, config_digest"
        " FROM research_module_state WHERE module_id = ?",
        (MODULE_ID,),
    ).fetchone()
    if row is None or not row["enabled"]:
        facts["module_state"] = "not_configured" if row is None else "disabled"
        facts["config_mode"] = "none" if row is None else "unknown"
        yield Check(
            "module_enabled",
            WARN,
            f"{MODULE_ID} is not enabled on this instance (the default)"
            if row is None
            else f"{MODULE_ID} is disabled on this instance",
            f"Propose the enable (POST /modules/{MODULE_ID}/enable), then approve it as the "
            "owner with `tessera modules approve`.",
        )
        yield from _skipped(("module_activation", "config_mode"), "the module is not enabled")
        return
    facts["module_state"] = "enabled"
    yield Check("module_enabled", OK, f"{MODULE_ID} is enabled")
    try:
        config = json.loads(row["config_json"])
        mode = _config_mode(config)
    except (TypeError, ValueError, RecursionError):
        config, mode = None, "invalid"
    facts["config_mode"] = mode
    yield _activation_check(item, row, config, connection)
    yield _config_check(mode)


def _skipped(ids: Sequence[str], reason: str, hint: str | None = None) -> Iterator[Check]:
    for check_id in ids:
        yield Check(
            check_id, SKIP, f"not checked: {reason}", hint or "Fix the earlier checks first."
        )


INSTANCE_CHECKS = (
    "state_dir",
    "database_file",
    "database_readable",
    "schema_version",
    "module_enabled",
    "module_activation",
    "config_mode",
)
_UNREAD_FACTS = {"schema_version": None, "module_state": "unknown", "config_mode": "unknown"}


def _path_check(check_id: str, path: Path, label: str, *, directory: bool) -> Check:
    kind = "directory" if directory else "regular file"
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        hint = (
            "Check --state-dir, or create an instance with `tessera init`."
            if directory
            else "Check --state-dir; this tool never creates a database."
        )
        return Check(check_id, FAIL, f"{label} does not exist", hint)
    except (OSError, ValueError) as error:
        return Check(
            check_id,
            FAIL,
            f"{label} cannot be inspected ({type(error).__name__})",
            "Run as the instance's owner and check the directory permissions.",
        )
    if stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode):
        return Check(check_id, OK, f"{label} exists")
    return Check(check_id, FAIL, f"{label} is not a {kind}", "Check --state-dir.")


def _instance_checks(
    state_dir: Path | None, item: dict[str, Any] | None, facts: dict[str, Any]
) -> list[Check]:
    if state_dir is None:
        return list(_skipped(INSTANCE_CHECKS, "no state directory was given", _SKIP_HINT))
    checks = [_path_check("state_dir", state_dir, "the state directory", directory=True)]
    database = state_dir / DATABASE_NAME
    if checks[-1].status == OK:
        checks.append(_path_check("database_file", database, DATABASE_NAME, directory=False))
    if checks[-1].status == OK:
        try:
            try:
                found = _database_checks(database, item, facts)
            except DatabaseChanged:
                facts.update(_UNREAD_FACTS)
                found = _database_checks(database, item, facts)  # once, from a fresh look
            checks.extend(found)
        except (DatabaseProblem, OSError, sqlite3.Error) as error:
            # Partial results of a failed read are dropped: one failed check says it all.
            facts.update(_UNREAD_FACTS)
            if isinstance(error, sqlite3.Error):
                error = _sqlite_problem(error)
            elif isinstance(error, OSError):
                error = DatabaseProblem(
                    f"the database cannot be opened ({type(error).__name__})",
                    "Run as the instance's owner and check the file permissions.",
                )
            checks.append(Check("database_readable", FAIL, error.summary, error.remediation))
    checks.extend(_skipped(INSTANCE_CHECKS[len(checks) :], "an earlier instance check failed"))
    return checks


def _database_checks(
    database: Path, item: dict[str, Any] | None, facts: dict[str, Any]
) -> list[Check]:
    with _open_read_only(database) as connection:
        version = _schema_version(connection)
        facts["schema_version"] = version
        return [
            Check("database_readable", OK, "the database opens read-only"),
            _schema_check(version, facts["expected_schema_version"]),
            *_module_checks(connection, item, facts),
        ]


# -- commands -------------------------------------------------------------------------------


def diagnose(state_dir: Path | None = None) -> Diagnosis:
    """Run every check, in a fixed order. Reads only.

    With a state directory, do not call this in a process that already has that control database
    open, such as the control plane: closing the handles here releases every POSIX lock that
    process holds on the file. Run the command line instead, which is a process of its own.
    """
    result = Diagnosis()
    facts = result.facts
    facts["trading_version"] = _dist_version("tessera-trading")
    facts["core_version"] = _dist_version("tessera-control")
    facts["expected_schema_version"] = _expected_schema()
    plugins, facts["plugins_switched_off"] = _plugins_check()
    discovery, item = _discovery_check()
    result.checks = [
        _python_check(),
        _package_check(
            "trading_package", "tessera_trading", "tessera-trading", facts["trading_version"]
        ),
        _data_files_check(),
        _package_check("core_package", "tessera_control", "tessera-control", facts["core_version"]),
        discovery,
        plugins,
        *_optional_checks(),
        *_instance_checks(state_dir, item, facts),
    ]
    return result


def _report(command: str, ok: bool, source: str | None, diagnosis: Diagnosis) -> dict[str, Any]:
    return {
        "command": command,
        "ok": ok,
        "notice": NOTICE,
        "authorizes_live_trading": False,
        "state_dir_source": source,
        "counts": {s: sum(c.status == s for c in diagnosis.checks) for s in STATUSES},
        "checks": [check.as_dict() for check in diagnosis.checks],
    }


def status_report(diagnosis: Diagnosis, source: str | None = None) -> dict[str, Any]:
    ok = not any(c.status == FAIL and c.id in HARD_FAILURES for c in diagnosis.checks)
    return {**_report("status", ok, source, diagnosis), "summary": dict(diagnosis.facts)}


def doctor_report(diagnosis: Diagnosis, source: str | None = None) -> dict[str, Any]:
    ok = not any(check.status == FAIL for check in diagnosis.checks)
    return _report("doctor", ok, source, diagnosis)


def readiness_report(diagnosis: Diagnosis, source: str | None = None) -> dict[str, Any]:
    by_id = {check.id: check for check in diagnosis.checks}
    stages, blockers = [], []
    for stage, ids in STAGES:
        blocking = [by_id[check_id] for check_id in ids if by_id[check_id].status != OK]
        stages.append({"id": stage, "ready": not blocking, "checks": list(ids)})
        blockers.extend({"stage": stage, **check.as_dict()} for check in blocking)
    ready = not blockers
    return {
        **_report("readiness", ready, source, diagnosis),
        "verdict": READY if ready else NOT_READY,
        "stages": stages,
        "blockers": blockers,
    }


REPORTS = {"status": status_report, "doctor": doctor_report, "readiness": readiness_report}


def _finding_lines(item: dict[str, Any]) -> list[str]:
    lines = [f"[{item['status']}] {item['id']}: {item['summary']}"]
    if item["status"] != OK and item["remediation"]:
        lines.append(f"    fix: {item['remediation']}")
    return lines


def render_text(report: dict[str, Any]) -> str:
    """The plain-text form of a report."""
    command = report["command"]
    lines = [f"tessera trading operator {command}", report["notice"], ""]
    if command == "status":
        for key, value in report["summary"].items():
            if value is None or isinstance(value, bool):
                shown = {None: "unknown", True: "yes", False: "no"}[value]
            else:
                shown = value
            lines.append(f"{key}: {shown}")
        for item in report["checks"]:
            if item["status"] in (WARN, FAIL):
                lines.extend(_finding_lines(item))
    elif command == "doctor":
        for item in report["checks"]:
            lines.extend(_finding_lines(item))
    else:
        lines.append(f"verdict: {report['verdict']}")
        for stage in report["stages"]:
            lines.append(f"[{'ready' if stage['ready'] else 'blocked'}] {stage['id']}")
        if report["blockers"]:
            lines.append("blockers:")
            for item in report["blockers"]:
                lines.extend(_finding_lines(item))
    counts = ", ".join(f"{count} {name}" for name, count in report["counts"].items())
    return "\n".join([*lines, "", f"checks: {counts}"])


def _state_dir(text: str) -> Path:
    if not text:
        raise argparse.ArgumentTypeError("must not be empty")
    return Path(text)


def _add_options(parser: argparse.ArgumentParser, *, top: bool) -> None:
    # SUPPRESS on the sub-parser keeps a value given before the command.
    parser.add_argument(
        "--json",
        action="store_true",
        default=False if top else argparse.SUPPRESS,
        help="print one JSON object",
    )
    parser.add_argument(
        "--state-dir",
        type=_state_dir,
        metavar="PATH",
        default=None if top else argparse.SUPPRESS,
        help=f"the instance's state directory (default: ${STATE_DIR_ENV}, else no instance)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tessera_trading.operator_cli", description=NOTICE
    )
    _add_options(parser, top=True)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("status", "summarize the installation and the instance"),
        ("doctor", "run every check and show how to fix each problem"),
        ("readiness", "say whether dry-run/paper research can start"),
    ):
        _add_options(commands.add_parser(name, help=text, description=NOTICE), top=False)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    state_dir, source = arguments.state_dir, "flag"
    if state_dir is None:
        named = os.environ.get(STATE_DIR_ENV)
        state_dir, source = (Path(named), "environment") if named else (None, None)
    report = REPORTS[arguments.command](diagnose(state_dir), source)
    print(json.dumps(report, indent=2) if arguments.json else render_text(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

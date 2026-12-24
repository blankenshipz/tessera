"""Is ``tessera.worldsim`` enabled on this instance? Read-only, and closed on any doubt.

A gate is a callable that returns True when the module is enabled. It may also raise
``WorldSimModuleDisabled`` to say why not. Any other result or exception means not enabled.

``registry_gate`` asks this process's module registry, so it fits code inside the control
service. Any other process has an empty registry and needs ``connection_gate``,
``state_dir_gate`` or its own predicate.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from tessera_worldsim import MODULE_ID

from ._errors import ViewRefused

_SQLITE_MAGIC = b"SQLite format 3\x00"
_WAL_FORMAT = 2  # header bytes 18 and 19 (write and read version) of a write-ahead-log file

MODULE_DISABLED = "worldsim_module_disabled"
Gate = Callable[[], bool]
_NOT_ENABLED = "the World Simulation module is not enabled on this instance"


class WorldSimModuleDisabled(ViewRefused):
    def __init__(self, detail: str = _NOT_ENABLED) -> None:
        super().__init__(MODULE_DISABLED, detail)


def registry_gate() -> bool:
    """True when this process has the module registered."""
    from tessera_control.research_modules import module_ids

    return MODULE_ID in module_ids()


def connection_gate(connection: sqlite3.Connection) -> Gate:
    """A gate over an open control database.

    The enabled row alone is not enough: as in core, the installed module must still match the
    digests that were approved. The check registers nothing.
    """

    def gate() -> bool:
        from tessera_control.research_module_state import get_state
        from tessera_control.research_modules import activation_problem, installed_module

        previous = connection.row_factory
        connection.row_factory = sqlite3.Row  # what core's readers expect
        try:
            row = get_state(connection, MODULE_ID)
            if row is None or not row["enabled"]:
                return False
            problem = activation_problem(installed_module(MODULE_ID), row, connection)
        finally:
            connection.row_factory = previous
        if problem is not None:
            raise WorldSimModuleDisabled(f"the module is enabled but not active ({problem})")
        return True

    return gate


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return None


def _read_only_uri(database: Path) -> str:
    """A URI that reads committed state only and creates no file beside the database.

    ``mode=ro`` alone creates ``-shm`` for a write-ahead-log database. With both side files
    present, ``readonly_shm`` uses them as they are. A log without its index can only be read by
    recovering it, which writes, so that is refused. With no log content a write-ahead-log
    database is complete in its main file and is read as ``immutable``.

    ``immutable`` takes no lock and ignores a ``-journal`` file, so a rollback-journal database is
    never read that way: there the main file can hold uncommitted pages. SQLite's own locking and
    journal check then refuse a database that is being written or was left mid-transaction.
    """
    uri = f"{database.as_uri()}?mode=ro"
    log = _size(database.with_name(database.name + "-wal"))
    index = _size(database.with_name(database.name + "-shm"))
    if log is not None and index is not None:
        return uri + "&readonly_shm=1"
    if log:
        raise WorldSimModuleDisabled("the instance database was not closed cleanly")
    with database.open("rb") as handle:
        header = handle.read(20)
    if not header.startswith(_SQLITE_MAGIC):
        raise WorldSimModuleDisabled("the instance database is not a SQLite database")
    return uri + ("&immutable=1" if _WAL_FORMAT in header[18:20] else "")


def state_dir_gate(state_dir: Path | str) -> Gate:
    """A gate over the control database in a state directory, opened read-only per check.

    Do not use it in a process that already has the database open, such as the control service:
    closing a file releases every POSIX lock that process holds on it, SQLite's included.
    """

    def gate() -> bool:
        from tessera_control.state_dir_resolution import DATABASE_NAME

        database = Path(state_dir).resolve() / DATABASE_NAME
        if not database.is_file():
            raise WorldSimModuleDisabled("there is no instance at the state directory")
        with closing(sqlite3.connect(_read_only_uri(database), uri=True)) as connection:
            connection.execute("PRAGMA query_only = ON")
            return connection_gate(connection)()

    return gate


def require_enabled(gate: Gate | None = None) -> None:
    """Raise ``WorldSimModuleDisabled`` unless the gate (default ``registry_gate``) says True."""
    try:
        enabled = (gate or registry_gate)()
    except WorldSimModuleDisabled:
        raise
    except Exception as failure:  # noqa: BLE001 - an unreadable instance has nothing enabled
        name = type(failure).__name__
        raise WorldSimModuleDisabled(f"the module state could not be read ({name})") from failure
    if enabled is not True:
        raise WorldSimModuleDisabled

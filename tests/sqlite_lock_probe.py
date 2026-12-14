"""Does another process see this process's SQLite locks? (ADR 0314)

SQLite's locks are POSIX ``fcntl`` locks owned by the process; closing any descriptor of the
file in this process cancels them all. The probe asks a child process for ``BEGIN EXCLUSIVE``
with no wait: while a connection here holds a transaction it must be refused."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_CHILD = """
import sqlite3, sys
connection = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)
try:
    connection.execute("BEGIN EXCLUSIVE")
    connection.execute("ROLLBACK")
    print("got exclusive")
except sqlite3.OperationalError as error:
    print("refused: " + str(error))
"""


def other_process_exclusive(database: Path) -> str:
    """``"got exclusive"`` or ``"refused: <SQLite message>"`` from a child process."""
    result = subprocess.run(
        [sys.executable, "-c", _CHILD, str(database)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return result.stdout.strip()

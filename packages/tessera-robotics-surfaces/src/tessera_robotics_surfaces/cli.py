"""``surfaces <verb>``: one read-only verb per surface, printing its view as JSON.

Each verb sends one GET to the running control service with the owner's header file, or reads a
local evidence snapshot with ``--snapshot-file``. With ``--owner-header`` the control service
decides whether the module is enabled (its route answers 409 when it is not), because a separate
command process does not hold the service's module registry. With ``--snapshot-file``,
``--state-dir`` reads the instance's enabled modules from its state directory without writing;
without ``--state-dir`` this process's registry decides. Exit 0 with JSON on stdout, or 2 with
``code: detail`` on stderr.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from pydantic import ValidationError

from tessera_robotics_surfaces import (
    SURFACES,
    EnabledFn,
    RoboticsSurfaceRefused,
    require_enabled,
)
from tessera_robotics_surfaces.views import RoboticsEvidenceStore, build_view

DEFAULT_CONTROL_URL = "http://127.0.0.1:8765"
AUTOMATION_LABEL = "tessera-cli:robotics-surfaces"
TIMEOUT_SECONDS = 60
MAX_HEADER_BYTES = 65_536
MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024
MAX_RESPONSE_BYTES = 256 * 1024 * 1024
MAX_ERROR_BYTES = 65_536
# Far deeper than any view. A fixed limit, because how deep Python itself can parse or print
# depends on its version.
MAX_RESPONSE_DEPTH = 64
BAD_RESPONSE = "control_bad_response"
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def add_parser(subcommands: Any) -> argparse.ArgumentParser:
    command = subcommands.add_parser("surfaces", help="read robotics evidence (read-only)")
    verbs = command.add_subparsers(dest="surface", required=True)
    for surface in SURFACES:
        verb = verbs.add_parser(surface.name, help=surface.help)
        for name, required in surface.query:
            kind: dict[str, Any] = {"type": int, "choices": range(5)} if name == "level" else {}
            verb.add_argument("--" + name.replace("_", "-"), required=required, **kind)
        source = verb.add_mutually_exclusive_group()
        source.add_argument(
            "--owner-header",
            type=Path,
            help="your private file with one 'Authorization: Bearer ...' line",
        )
        source.add_argument(
            "--snapshot-file",
            type=Path,
            help="read a local evidence snapshot (JSON) instead of the control service",
        )
        verb.add_argument(
            "--state-dir",
            type=Path,
            help="with --snapshot-file: the control state directory whose enabled modules decide",
        )
        verb.add_argument("--control-url", default=DEFAULT_CONTROL_URL)
        verb.set_defaults(handler=run, surface_entry=surface)
    return command


def _origin(value: str) -> str:
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        host = port = None
    if (
        port is None
        or host not in _LOOPBACK
        or url.scheme != "http"
        or url.username
        or url.password
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
    ):
        raise RoboticsSurfaceRefused(
            "control_url_invalid", "it must be a loopback http://HOST:PORT origin"
        )
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def _authorization(path: Path) -> str:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            private = (
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and not stat.S_IMODE(info.st_mode) & 0o077
            )
            text = stream.read(MAX_HEADER_BYTES).decode("ascii").strip() if private else ""
    except (OSError, UnicodeDecodeError):
        raise RoboticsSurfaceRefused("owner_header_invalid", "the file could not be read") from None
    if not private:
        raise RoboticsSurfaceRefused(
            "owner_header_invalid", "it must be a private regular file owned by you"
        )
    name, _, value = text.partition(": ")
    if name != "Authorization" or not value.startswith("Bearer ") or not value.isprintable():
        raise RoboticsSurfaceRefused(
            "owner_header_invalid", "it is not one Authorization: Bearer line"
        )
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_arguments: Any) -> None:
        return None


def fetch(control_url: str, owner_header: Path, path: str) -> Any:
    """One GET, to loopback, with no proxy and no redirect."""
    request = urllib.request.Request(
        _origin(control_url) + path,
        headers={
            "Authorization": _authorization(owner_header),
            "X-Tessera-Automation": AUTOMATION_LABEL,
        },
        method="GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise _refusal(error.code, _error_body(error)) from None
    except OSError as error:
        raise RoboticsSurfaceRefused("control_unreachable", type(error).__name__) from None
    except (http.client.HTTPException, ValueError) as error:
        raise RoboticsSurfaceRefused(
            BAD_RESPONSE, f"the answer is not valid HTTP ({type(error).__name__})"
        ) from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise RoboticsSurfaceRefused(BAD_RESPONSE, f"the answer is over {MAX_RESPONSE_BYTES} bytes")
    try:
        answer = json.loads(raw, parse_constant=_no_constant)
    except RecursionError:
        raise RoboticsSurfaceRefused(BAD_RESPONSE, "the answer is nested too deeply") from None
    except ValueError:
        raise RoboticsSurfaceRefused(BAD_RESPONSE, "the answer is not JSON") from None
    if _deeper_than(answer, MAX_RESPONSE_DEPTH):
        raise RoboticsSurfaceRefused(BAD_RESPONSE, "the answer is nested too deeply")
    return answer


def _deeper_than(value: Any, limit: int) -> bool:
    """Whether arrays and objects nest more than ``limit`` deep. Walks level by level, so it
    cannot run out of stack itself."""
    level = [value]
    for _ in range(limit + 1):
        level = [item for item in level if isinstance(item, dict | list)]
        if not level:
            return False
        level = [
            child for item in level for child in (item.values() if isinstance(item, dict) else item)
        ]
    return True


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _error_body(error: urllib.error.HTTPError) -> bytes:
    try:
        with error:
            return error.read(MAX_ERROR_BYTES)
    except (http.client.HTTPException, OSError, ValueError):
        return b""  # the status still says what happened


def _refusal(status: int, body: bytes) -> RoboticsSurfaceRefused:
    try:
        found = json.loads(body)
        code, detail = found.get("code"), str(found.get("detail"))
    except (ValueError, AttributeError, RecursionError):
        code, detail = None, f"HTTP {status}"
    if not code or not isinstance(code, str):
        code = "control_refused"
    return RoboticsSurfaceRefused(code, detail.removeprefix(f"{code}: "))


def read_snapshot(path: Path) -> RoboticsEvidenceStore:
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_SNAPSHOT_BYTES + 1)
    except OSError as error:
        raise RoboticsSurfaceRefused("snapshot_unreadable", type(error).__name__) from None
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise RoboticsSurfaceRefused("snapshot_too_large", f"over {MAX_SNAPSHOT_BYTES} bytes")
    try:
        return RoboticsEvidenceStore.model_validate(json.loads(raw))
    except ValidationError as error:
        first = error.errors(include_url=False, include_input=False)[0]
        where = ".".join(str(part) for part in first["loc"]) or "snapshot"
        raise RoboticsSurfaceRefused("snapshot_invalid", f"{where}: {first['msg']}") from None
    except (ValueError, RecursionError):
        raise RoboticsSurfaceRefused("snapshot_invalid", "the file is not JSON") from None


def _printable(text: str) -> str:
    """``text`` with any lone surrogate escaped, so that every stream can print it."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _wal_mode(database: Path) -> bool:
    """Whether the database header says WAL mode (read/write format version 2)."""
    with database.open("rb") as stream:
        header = stream.read(20)
    return len(header) == 20 and header[:16] == b"SQLite format 3\x00" and 2 in header[18:20]


def _copy_with_wal(database: Path, wal: Path, scratch: Path) -> Path:
    """Copy ``database`` and its WAL into ``scratch``; copy again if either changed meanwhile."""
    target = scratch / database.name
    target_wal = scratch / wal.name

    def stamp() -> tuple[tuple[int, int], tuple[int, int] | None]:
        info = database.stat()
        wal_info = wal.stat() if wal.is_file() else None
        return (
            (info.st_size, info.st_mtime_ns),
            None if wal_info is None else (wal_info.st_size, wal_info.st_mtime_ns),
        )

    for _ in range(5):
        before = stamp()
        shutil.copyfile(database, target)
        if before[1] is not None:
            shutil.copyfile(wal, target_wal)
        elif target_wal.exists():
            target_wal.unlink()
        if stamp() == before:
            return target
    raise OSError("the state database kept changing while it was copied")


def instance_enabled(state_dir: Path) -> EnabledFn:
    """Whether the instance in ``state_dir`` has the robotics module enabled and able to activate.

    Reads ``tessera.sqlite3`` and never changes the database or its ``-wal`` file. A WAL-mode
    database whose ``-wal`` and ``-shm`` side files exist (a running service keeps them) is read
    in place, read-only. SQLite may still update its shared-memory ``-shm`` index while it reads;
    that file holds no data of its own. Otherwise a WAL-mode reader would create those side
    files, so the database, with its WAL if any, is copied to a temporary directory that is
    deleted afterwards. Anything that
    cannot be read counts as not enabled.
    """

    answer: list[bool] = []  # one command asks twice (here and in the view builder)

    def check() -> bool:
        if not answer:
            answer.append(read())
        return answer[0]

    def read() -> bool:
        try:
            from tessera_robotics import MODULE_ID

            from tessera_control import research_modules
            from tessera_control.research_module_state import get_state
            from tessera_control.store import DATABASE_NAME

            database = (state_dir / DATABASE_NAME).resolve()
            if not database.is_file():
                return False

            def enabled_in(path: Path, query: str) -> bool:
                connection = sqlite3.connect(path.as_uri() + query, uri=True)
                connection.row_factory = sqlite3.Row
                try:
                    row = get_state(connection, MODULE_ID)
                    if row is None or not row["enabled"]:
                        return False
                    item = research_modules.installed_module(MODULE_ID)
                    return research_modules.activation_problem(item, row, connection) is None
                finally:
                    connection.close()

            wal = database.with_name(database.name + "-wal")
            shm = database.with_name(database.name + "-shm")
            # With both side files present a read-only reader creates nothing. Otherwise a
            # WAL-mode reader would create them, so read a private copy instead, made only on
            # that path.
            if wal.is_file() and shm.is_file():
                return enabled_in(database, "?mode=ro")
            if not (wal.is_file() or _wal_mode(database)):
                return enabled_in(database, "?mode=ro")
            with tempfile.TemporaryDirectory(prefix="robotics-state-") as scratch:
                return enabled_in(_copy_with_wal(database, wal, Path(scratch)), "?mode=ro")
        except Exception:  # noqa: BLE001 - an unanswerable question means not enabled
            return False

    return check


def _check_query(query: dict[str, Any]) -> None:
    for name, value in query.items():
        if _printable(str(value)) != str(value):  # an argument with bytes that are not text
            raise RoboticsSurfaceRefused("filter_invalid", f"{name} is not valid UTF-8 text")


def _answer(arguments: argparse.Namespace, enabled_fn: EnabledFn | None) -> Any:
    surface = arguments.surface_entry
    query = {name: getattr(arguments, name) for name, _required in surface.query}
    query = {name: value for name, value in query.items() if value is not None}
    state_dir = getattr(arguments, "state_dir", None)
    if arguments.snapshot_file is not None:
        if state_dir is not None and enabled_fn is None:
            enabled_fn = instance_enabled(state_dir)
        require_enabled(enabled_fn)
        _check_query(query)
        store = read_snapshot(arguments.snapshot_file)
        return build_view(surface.name, store, query, enabled_fn)
    if state_dir is not None and arguments.owner_header is None:
        raise RoboticsSurfaceRefused("state_dir_invalid", "--state-dir is only for --snapshot-file")
    if arguments.owner_header is None:
        require_enabled(enabled_fn)
        _check_query(query)
        raise RoboticsSurfaceRefused(
            "source_required", "give --owner-header for the control service, or --snapshot-file"
        )
    _check_query(query)
    # The service checks its own enabled state and credentials, and answers with a coded refusal.
    path = surface.path + ("?" + urlencode(query) if query else "")
    return fetch(arguments.control_url, arguments.owner_header, path)


def run(arguments: argparse.Namespace, *, enabled_fn: EnabledFn | None = None) -> int:
    try:
        text = json.dumps(_answer(arguments, enabled_fn), indent=2, sort_keys=True)
    except RoboticsSurfaceRefused as error:
        print(_printable(str(error)), file=sys.stderr)
        return 2
    sys.stdout.write(text + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera robotics")
    add_parser(parser.add_subparsers(dest="robotics_command", required=True))
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

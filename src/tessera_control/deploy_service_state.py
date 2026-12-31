"""What the systemd services of a deploy run, and whether they run the installed release.

A restart proves nothing by itself: a service restarted before the release was installed keeps the
old code in memory, and one the plan does not list is never restarted at all. This module reads,
and never changes, three facts per unit: the virtualenv its command runs from, when its main
process started (``/proc``), and when the newest ``tessera_*`` file of that virtualenv was written.
A process that started before that file was written does not run the installed release. For an
editable install the files are those of the checkout the virtualenv imports from.

Only a plan whose services are managed with ``systemctl`` (or name a ``unit``) is inspected. Every
query is a fixed ``systemctl show`` or ``systemctl list-units`` argument list, run without a shell.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import deploy_venv_identity

Query = Callable[[list[str], int], tuple[int, str]]

QUERY_TIMEOUT_SECONDS = 30
MAX_QUERY_CHARS = 256 * 1024
# Clock ticks and coarse file times: a start this little before a file time is not older.
CLOCK_SLACK_SECONDS = 0.05
UNIT_PATTERN = r"^[A-Za-z0-9:_.@-]{1,200}\.service$"
_UNIT = re.compile(UNIT_PATTERN)
_START_VERBS = frozenset({"start", "restart", "reload-or-restart", "try-restart"})
# The Salad guardian and executor: restarting one can end a paid run, so the refusal says when.
_SALAD = re.compile(r"salad[-_](?:safety|guardian|executor)")
_AGENT_HOST = "tessera_agent.agent_supervisor"


@dataclass(frozen=True)
class Unit:
    """One service unit and the ``systemctl`` words that reach its manager."""

    manager: tuple[str, ...]
    name: str


@dataclass(frozen=True)
class UnitState:
    unit: Unit
    readable: bool
    loaded: bool = False
    active: bool = False
    pid: int = 0
    command: tuple[str, ...] = ()
    venv: str | None = None

    @property
    def salad(self) -> bool:
        return any(_SALAD.search(word) for word in (self.unit.name, *self.command))

    @property
    def agent_manifest(self) -> str | None:
        """The ``--manifest`` file of a unit that runs the agent host."""
        if not self.hosts_agents:
            return None
        for index, word in enumerate(self.command):
            if word.startswith("--manifest="):
                return word.partition("=")[2] or None
            if word == "--manifest" and index + 1 < len(self.command):
                return self.command[index + 1]
        return None

    @property
    def hosts_agents(self) -> bool:
        return _AGENT_HOST in self.command


def unit_of(service: Any) -> Unit | None:
    """The unit a plan service restarts: its ``unit``, else the one its ``restart_argv`` names."""
    argv = list(service.restart_argv)
    at = next((i for i, word in enumerate(argv) if os.path.basename(word) == "systemctl"), None)
    options = [] if at is None else [word for word in argv[at + 1 :] if word.startswith("-")]
    # Read-only queries need no privilege: a ``sudo`` prefix that may only restart or stop
    # would make every ``show`` fail. Only ``--user`` changes which manager is asked.
    manager = ("systemctl",)

    if "--user" in options:
        manager += ("--user",)
    named = getattr(service, "unit", None)
    if named is not None:
        return Unit(manager, named)
    if at is None or any(word.startswith(("-M", "--machine", "-H", "--host")) for word in options):
        return None
    words = [word for word in argv[at + 1 :] if not word.startswith("-")]
    if len(words) != 2 or words[0] not in _START_VERBS:
        return None
    name = words[1] if "." in words[1] else words[1] + ".service"
    return Unit(manager, name) if _UNIT.match(name) else None


def managed(plan: Any) -> dict[str, Unit]:
    """The systemd unit of each plan service that has one, in plan order."""
    found = {service.name: unit_of(service) for service in plan.services}
    return {name: unit for name, unit in found.items() if unit is not None}


def default_query(argv: list[str], timeout: int) -> tuple[int, str]:
    """Run one fixed query; standard output only, and only ``PATH`` and what ``--user`` needs."""
    keep = ("PATH", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    try:
        done = subprocess.run(  # noqa: S603
            argv, capture_output=True, timeout=timeout, check=False, env=env
        )
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError:
        return 127, ""
    return done.returncode, done.stdout.decode("utf-8", "replace")[:MAX_QUERY_CHARS]


def _venv_of(words: Sequence[str]) -> str | None:
    """The virtualenv a command runs from: the first ``<venv>/bin/<program>`` among its words.

    The path is kept as written (not resolved): a venv's ``python`` is a link out of it."""
    for word in words:
        path = Path(word)
        if path.is_absolute() and path.parent.name == "bin":
            venv = path.parent.parent
            if (venv / "pyvenv.cfg").is_file():
                return str(venv)
    return None


class Inspector:
    """Reads units and processes; every source of facts can be replaced in a test."""

    def __init__(
        self,
        query: Query = default_query,
        *,
        proc: Path = Path("/proc"),
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.query, self.proc, self.wall = query, proc, wall

    def state(self, unit: Unit) -> UnitState:
        properties = ("LoadState", "ActiveState", "MainPID", "ExecStart")
        argv = [*unit.manager, "show", unit.name, "--no-pager"]
        argv += [f"--property={name}" for name in properties]
        code, out = self.query(argv, QUERY_TIMEOUT_SECONDS)
        found: dict[str, str] = {}
        for line in out.splitlines():
            name, separator, value = line.partition("=")
            if separator and name in properties:
                found.setdefault(name, value)
        if code != 0 or "LoadState" not in found or "ActiveState" not in found:
            return UnitState(unit, readable=False)
        pid = int(found["MainPID"]) if found.get("MainPID", "").isdigit() else 0
        start = found.get("ExecStart", "")
        words = re.search(r"argv\[\]=(.*?) ; ignore_errors=", start)
        path = re.search(r"path=(\S+) ;", start)
        command = tuple(words[1].split()) if words else ()
        # The unit's command first: after an edit it is what the next start runs. A wrapper script
        # shows its virtualenv only in the running process.
        venv = _venv_of([*([path[1]] if path else []), *command]) or _venv_of(self._cmdline(pid))
        return UnitState(
            unit,
            readable=True,
            loaded=found["LoadState"] == "loaded",
            active=found["ActiveState"] in {"active", "reloading"},
            pid=pid,
            command=command,
            venv=venv,
        )

    def running(self, manager: tuple[str, ...]) -> list[Unit] | None:
        """The running ``tessera*`` services of one manager, by name; None when unreadable."""
        argv = [*manager, "list-units", "tessera*.service", "--state=running", "--plain"]
        argv += ["--no-legend", "--no-pager", "--full"]
        code, out = self.query(argv, QUERY_TIMEOUT_SECONDS)
        if code != 0:
            return None
        names = {line.split()[0] for line in out.splitlines() if line.strip()}
        return [Unit(manager, name) for name in sorted(names) if _UNIT.match(name)]

    def _cmdline(self, pid: int) -> list[str]:
        if pid <= 0:
            return []
        try:
            raw = (self.proc / str(pid) / "cmdline").read_bytes()
        except OSError:
            return []
        return [word.decode("utf-8", "replace") for word in raw.split(b"\0") if word]

    def started(self, pid: int) -> float | None:
        """When process ``pid`` started, in wall-clock seconds; None when it cannot be read."""
        if pid <= 0:
            return None
        try:
            stat = (self.proc / str(pid) / "stat").read_text()
            uptime = float((self.proc / "uptime").read_text().split()[0])
            # The name in parentheses may hold spaces; field 22 (start time) follows it.
            ticks = int(stat.rpartition(")")[2].split()[19])
            return self.wall() - (uptime - ticks / os.sysconf("SC_CLK_TCK"))
        except (OSError, ValueError, IndexError):
            return None


@dataclass(frozen=True)
class Found:
    """The units of one plan: those it restarts, by service name, and other running ones."""

    planned: dict[str, UnitState]
    unlisted: tuple[UnitState, ...]
    unreadable_managers: int = 0


def find(plan: Any, inspector: Inspector) -> Found:
    units = managed(plan)
    planned = {name: inspector.state(unit) for name, unit in units.items()}
    # ``sudo systemctl`` and ``systemctl`` reach one manager; only ``--user`` is another.
    managers: dict[bool, tuple[str, ...]] = {}
    for unit in units.values():
        managers.setdefault("--user" in unit.manager, unit.manager)
    names = {("--user" in unit.manager, unit.name) for unit in units.values()}
    unlisted: list[UnitState] = []
    unreadable = 0
    for user, manager in sorted(managers.items()):
        running = inspector.running(manager)
        if running is None:
            unreadable += 1
            continue
        for unit in running:
            if (user, unit.name) in names:
                continue
            state = inspector.state(unit)
            if state.venv is not None and (
                deploy_venv_identity.holds_core(state.venv)
                or deploy_venv_identity.editable_install(state.venv) is not None
            ):
                unlisted.append(state)
    return Found(planned, tuple(unlisted), unreadable)


def process_row(
    state: UnitState, inspector: Inspector, installed: dict[str, float | None]
) -> dict[str, Any]:
    """One unit's process against the files of its virtualenv. ``status`` is ``current``,
    ``stale`` (it started before the newest installed file was written), ``not_running``,
    ``unreadable``, ``editable_unresolved`` (an editable install whose checkout cannot be found)
    or ``not_installed`` (its command names no virtualenv that holds ``tessera_control``: a source
    path, or not this software). ``editable`` and ``checkout`` say which checkout an editable
    install imports from; its newest source file is then the install time."""
    row: dict[str, Any] = {
        "unit": state.unit.name,
        "venv": state.venv,
        "editable": False,
        "checkout": None,
        "pid": state.pid or None,
        "started_at": None,
        "installed_at": None,
    }
    if not state.readable:
        return {**row, "status": "unreadable"}
    if not state.active or state.pid <= 0:
        return {**row, "status": "not_running"}
    started = inspector.started(state.pid)
    row["started_at"] = None if started is None else round(started, 2)
    if state.venv is None:
        return {**row, "status": "not_installed"}
    if not deploy_venv_identity.holds_core(state.venv):
        editable = deploy_venv_identity.editable_install(state.venv)
        if editable is None:
            return {**row, "status": "not_installed"}
        row.update(editable=True, checkout=editable.checkout)
        if editable.root is None:
            return {**row, "status": "editable_unresolved"}
    if state.venv not in installed:
        installed[state.venv] = deploy_venv_identity.installed_at(state.venv)
    newest = installed[state.venv]
    row["installed_at"] = None if newest is None else round(newest, 2)
    if started is None or newest is None:
        return {**row, "status": "unreadable"}
    stale = started + CLOCK_SLACK_SECONDS < newest
    return {**row, "status": "stale" if stale else "current"}


__all__ = [
    "UNIT_PATTERN",
    "Found",
    "Inspector",
    "Unit",
    "UnitState",
    "default_query",
    "find",
    "managed",
    "process_row",
    "unit_of",
]

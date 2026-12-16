"""The executor's live-check child: started to outlive its parent, named on disk, re-adoptable.

The campaign executor starts each route's ``salad_live_check --run`` in its own session and
process group, with stdin from ``/dev/null`` and stdout/stderr in private files (never a pipe,
which would break once the executor is gone), then writes an owner-only marker naming the
child: pid, its ``/proc`` start time, boot id, argv, launch time and wall-clock deadline. An
executor that crashes, is OOM-killed or restarts (``KillMode=process``) leaves the child
running; the next executor finds the marker beside the route's receipt directory, checks the
process is the very same one (start time, boot id, process group, exact command line) and waits
for it instead of reporting the route lost (ADR 0242). A process that does not match is gone.

The marker and the output files live in a private sibling of the receipt directory
(``<receipts>-child``): the live check refuses a receipt directory that is not empty.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

MARKER_SCHEMA = "tessera.salad.live-child.v1"
MARKER_NAME = "child.json"
STDOUT_NAME = "stdout"
STDERR_NAME = "stderr"
CHILD_DIR_SUFFIX = "-child"
# How often a wait looks at the child, and how long a terminated group gets after SIGTERM
# before SIGKILL (the live check defers SIGTERM, so this is only a short courtesy).
POLL_SECONDS = 1.0
TERMINATE_GRACE_SECONDS = 5.0
# ADR 0329: before that, a child past its deadline is first asked to wind up: the live check
# answers this signal by writing its receipt as it stands and leaving (its ``HardStop``; the
# same number as ``salad_live_check.WINDUP_SIGNAL``). Sent to the leader only. A child that does
# not handle it (an older live check) ends at once or ignores it; SIGTERM and SIGKILL follow.
WINDUP_SIGNAL = signal.SIGUSR1
WINDUP_GRACE_SECONDS = 20.0
REAP_SECONDS = 5.0
_MARKER_CAP = 65536
_TAIL_CAP = 65536


def child_directory(receipt_dir: Path) -> Path:
    receipt_dir = Path(receipt_dir)
    return receipt_dir.with_name(receipt_dir.name + CHILD_DIR_SUFFIX)


def _boot_id() -> str | None:
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as handle:
            return handle.read(64).strip() or None
    except OSError:
        return None


def _proc_stat(pid: int) -> tuple[str, int, int] | None:
    """``(state, process group, start time in clock ticks)`` of ``pid``, else None."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            raw = handle.read(4096)
    except OSError:
        return None
    # The command name (field 2) may hold spaces or parentheses: split after the last ')'.
    fields = raw[raw.rfind(b")") + 2 :].split()
    try:
        return fields[0].decode("ascii"), int(fields[2]), int(fields[19])
    except (IndexError, ValueError, UnicodeDecodeError):
        return None


def _group_has_members(group: int) -> bool:
    """Whether any process is still in process group and session ``group`` (``/proc`` scan).

    While one is, the kernel cannot hand ``group`` out as a new process id, so the group can
    be signalled even after its leader has gone without ever reaching a reused id."""
    try:
        names = os.listdir("/proc")
    except OSError:
        return False
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as handle:
                raw = handle.read(4096)
            fields = raw[raw.rfind(b")") + 2 :].split()
            if (
                int(fields[2]) == group
                and int(fields[3]) == group
                and fields[0] not in (b"Z", b"X")
            ):
                return True
        except (OSError, IndexError, ValueError):
            continue
    return False


def _cmdline(pid: int) -> list[str] | None:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            raw = handle.read(1 << 20)
    except OSError:
        return None
    if not raw.endswith(b"\0"):
        return None
    try:
        return [part.decode() for part in raw[:-1].split(b"\0")]
    except UnicodeDecodeError:
        return None


def _open_private(path: Path, flags: int) -> int:
    """An owner-only regular file opened without following a final symlink."""
    descriptor = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC)
    info = os.fstat(descriptor)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        os.close(descriptor)
        raise ValueError("private file unavailable")
    return descriptor


def read_tail(path: Path, cap: int = _TAIL_CAP) -> bytes:
    """The last ``cap`` bytes of a private output file; empty when it is missing or not private."""
    try:
        descriptor = _open_private(path, os.O_RDONLY)
    except (OSError, ValueError):
        return b""
    try:
        size = os.fstat(descriptor).st_size
        os.lseek(descriptor, max(0, size - cap), os.SEEK_SET)
        return os.read(descriptor, cap)
    except OSError:
        return b""
    finally:
        os.close(descriptor)


def _write_marker(directory: Path, document: dict[str, Any]) -> None:
    temporary = directory / (MARKER_NAME + ".tmp")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    with os.fdopen(descriptor, "w") as handle:
        json.dump(document, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, directory / MARKER_NAME)
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _read_marker(directory: Path) -> dict[str, Any] | None:
    try:
        info = os.lstat(directory)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            return None
        descriptor = _open_private(directory / MARKER_NAME, os.O_RDONLY)
    except (OSError, ValueError):
        return None
    try:
        raw = os.read(descriptor, _MARKER_CAP + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if not 0 < len(raw) <= _MARKER_CAP:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if type(value) is dict and value.get("schema") == MARKER_SCHEMA else None


class LiveChild:
    """One live-check child, started here (``popen``) or adopted from its marker."""

    def __init__(
        self,
        *,
        pid: int,
        start_ticks: int,
        boot_id: str | None,
        argv: Sequence[str],
        deadline_wall: float,
        directory: Path,
        popen: subprocess.Popen | None = None,
        deadline_monotonic: float | None = None,
    ) -> None:
        self.pid, self.start_ticks, self.boot_id = pid, start_ticks, boot_id
        self.argv = list(argv)
        self.deadline_wall, self.deadline_monotonic = deadline_wall, deadline_monotonic
        self.directory, self.popen = directory, popen

    @property
    def stdout_path(self) -> Path:
        return self.directory / STDOUT_NAME

    @property
    def stderr_path(self) -> Path:
        return self.directory / STDERR_NAME

    def same_process(self, *, full: bool = False) -> bool:
        """Whether ``pid`` is still this exact, unreaped child (pid reuse is a different one).

        A child this process started is judged by its own unreaped handle alone (its pid cannot
        be reused before it is reaped). An adopted one by ``/proc``: its start time, boot and
        process group, and with ``full`` (adoption) its exact command line too. A live process
        keeps its ``/proc`` entry and start time until it is reaped (an exiting one is a zombie
        first), so a wait never takes an exiting child for gone before it has ended."""
        if self.popen is not None:
            return self.popen.poll() is None
        found = _proc_stat(self.pid)
        if found is None:
            return False
        state, group, start = found
        return (
            state not in ("Z", "X", "x")
            and start == self.start_ticks
            and group == self.pid
            and _boot_id() == self.boot_id
            and (not full or _cmdline(self.pid) == self.argv)
        )

    def alive(self) -> bool:
        if self.popen is not None:
            return self.same_process()
        try:
            # Reaps the child when this very process is its parent (an executor object of this
            # process started it); any other parent reaps it itself.
            os.waitpid(self.pid, os.WNOHANG)
        except OSError:
            pass
        return self.same_process()

    def expired(self) -> bool:
        if self.deadline_monotonic is not None and time.monotonic() >= self.deadline_monotonic:
            return True
        return time.time() >= self.deadline_wall

    def wait(self, *, poll_seconds: float = POLL_SECONDS) -> bool:
        """Poll until the child ends (True) or its deadline passes (False, group terminated)."""
        while self.alive():
            if self.expired():
                self.terminate(poll_seconds=poll_seconds)
                return False
            time.sleep(poll_seconds)
        return True

    def _signal_group(self, number: int) -> bool:
        # The group id is the child's pid (its own session); signalled only while the leader
        # is still the same process, so a reused id is never signalled.
        if not self.same_process():
            return False
        try:
            os.killpg(self.pid, number)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    def _windup(self, seconds: float, poll_seconds: float) -> bool:
        """Ask the leader to write its receipt and leave; True when it is gone within
        ``seconds``. Signalled only while it is still the same process."""
        if not self.same_process():
            return not self.alive()
        try:
            os.kill(self.pid, WINDUP_SIGNAL)
        except (ProcessLookupError, PermissionError):
            return not self.alive()
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if not self.alive():
                return True
            time.sleep(min(poll_seconds, 0.1))
        return not self.alive()

    def terminate(
        self,
        *,
        grace_seconds: float | None = None,
        poll_seconds: float = POLL_SECONDS,
        windup_seconds: float | None = None,
    ) -> None:
        """Ask the child to wind up (it writes its receipt), then SIGTERM its process group,
        then SIGKILL after a short grace; bounded."""
        if grace_seconds is None:
            grace_seconds = TERMINATE_GRACE_SECONDS
        if windup_seconds is None:
            windup_seconds = WINDUP_GRACE_SECONDS
        if windup_seconds > 0 and self._windup(windup_seconds, poll_seconds):
            # The leader left on the wind-up; anything it started is still ended with it.
            if _group_has_members(self.pid):
                try:
                    os.killpg(self.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                end = time.monotonic() + REAP_SECONDS
                while _group_has_members(self.pid) and time.monotonic() < end:
                    time.sleep(0.05)
            return
        if not self._signal_group(signal.SIGTERM):
            self.alive()  # reap, if it is ours
            return
        end = time.monotonic() + grace_seconds
        while time.monotonic() < end:
            if not self.alive():
                return
            time.sleep(min(poll_seconds, 0.1))
        self._signal_group(signal.SIGKILL)
        end = time.monotonic() + REAP_SECONDS
        while self.alive() and time.monotonic() < end:
            time.sleep(0.05)


def spawn(
    argv: Sequence[str],
    receipt_dir: Path,
    timeout: float,
    *,
    on_marker_error: Callable[[BaseException], None] | None = None,
) -> LiveChild:
    """Start ``argv`` to outlive this process and write its marker; the caller waits for it.

    The private child directory must not exist yet: a route is launched once. Output goes to
    owner-only files there, never a pipe. A marker that cannot be written leaves the child
    running (it may already be spending) and waited for here, as before markers existed."""
    directory = child_directory(receipt_dir)
    directory.mkdir(mode=0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    stdout = os.open(directory / STDOUT_NAME, flags, 0o600)
    try:
        stderr = os.open(directory / STDERR_NAME, flags, 0o600)
        try:
            launched_wall, launched_monotonic = time.time(), time.monotonic()
            popen = subprocess.Popen(
                list(argv),
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            os.close(stderr)
    finally:
        os.close(stdout)
    found = _proc_stat(popen.pid)
    child = LiveChild(
        pid=popen.pid,
        start_ticks=found[2] if found else -1,
        boot_id=_boot_id(),
        argv=argv,
        deadline_wall=launched_wall + timeout,
        deadline_monotonic=launched_monotonic + timeout,
        directory=directory,
        popen=popen,
    )
    try:
        if found is None:
            raise OSError("child start time unreadable")
        _write_marker(
            directory,
            {
                "schema": MARKER_SCHEMA,
                "pid": child.pid,
                "start_ticks": child.start_ticks,
                "boot_id": child.boot_id,
                "argv": child.argv,
                "receipt_directory": str(receipt_dir),
                "launched_at": launched_wall,
                "deadline_at": child.deadline_wall,
                "timeout_seconds": timeout,
            },
        )
    except Exception as error:  # noqa: BLE001 - the child runs on; only re-adoption is lost
        if on_marker_error is not None:
            on_marker_error(error)
    return child


def adopt(receipt_dir: Path, command: Sequence[str]) -> LiveChild | None:
    """The still-running child a marker names for ``receipt_dir``, else None (gone).

    The process must be the marker's very process (start time, boot id, its own process group,
    the exact recorded command line) and that command line the live check's for this receipt
    directory: ``command`` (the interpreter path aside, which may move with a reinstall)
    followed by ``--run --server-config <config> --receipt-directory <receipt_dir>``."""
    directory = child_directory(receipt_dir)
    marker = _read_marker(directory)
    if marker is None:
        return None
    pid, start, boot, argv = (
        marker.get("pid"),
        marker.get("start_ticks"),
        marker.get("boot_id"),
        marker.get("argv"),
    )
    deadline = marker.get("deadline_at")
    prefix = list(command)
    if not (
        type(pid) is int
        and pid > 1
        and type(start) is int
        and start >= 0
        and (boot is None or type(boot) is str)
        and type(argv) is list
        and all(type(part) is str for part in argv)
        and type(deadline) in (int, float)
        and marker.get("receipt_directory") == str(receipt_dir)
        and len(argv) == len(prefix) + 5
        and argv[1 : len(prefix)] == prefix[1:]
        and argv[len(prefix)] == "--run"
        and argv[len(prefix) + 1] == "--server-config"
        and argv[len(prefix) + 3 :] == ["--receipt-directory", str(receipt_dir)]
    ):
        return None
    child = LiveChild(
        pid=pid,
        start_ticks=start,
        boot_id=boot,
        argv=argv,
        deadline_wall=float(deadline),
        directory=directory,
    )
    try:
        os.waitpid(pid, os.WNOHANG)  # reaped first if this very process is its parent
    except OSError:
        pass
    return child if child.same_process(full=True) else None


def has_marker(receipt_dir: Path) -> bool:
    return _read_marker(child_directory(receipt_dir)) is not None

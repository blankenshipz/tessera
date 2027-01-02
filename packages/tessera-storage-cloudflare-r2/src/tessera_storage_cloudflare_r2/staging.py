"""The worker's side of load, process, publish and unload. Standard library only.

A *staging plan* is a JSON file the control side issues (``plans.py``). It lists the files of one
dataset slice with their sizes and sha256 and, for each, short-lived presigned URLs; it can also
hold upload URLs for results. It contains no secret, vendor key or control credential. Its URLs
are bearer tokens until they expire, though: whoever has the file can use them, so it is written
0600, and nothing here prints, logs or raises one. The upload URLs can be issued to outlive the
downloads (``outputs.expires_at``), for a job that runs longer than an hour.

``staged`` loads a plan into one new directory under a scratch root, yields it and always removes
it again, results included. The ``run`` command keeps the results of a job that succeeded when
they could not be published. On a worker::

    python -m tessera_storage_cloudflare_r2.staging run --plan plan.json \\
        --scratch-root /scratch --budget-bytes 20000000000 -- python job.py

The command finds its inputs in ``$TESSERA_STAGE_DATA`` and writes results into
``$TESSERA_STAGE_OUT``. ``load`` and ``unload`` do the two halves separately, ``publish`` uploads
results, and ``sweep`` removes what killed sessions left. This file imports nothing of Tessera,
so a worker without the package can run a copy of it: ``python staging.py run ...``.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

PLAN_FORMAT = "tessera-staging-plan-v1"
OUTPUTS_FORMAT = "tessera-staging-outputs-v1"
MIN_EXPIRES, MAX_EXPIRES = 60, 3600  # seconds a plan's URLs may live
MAX_OUTPUT_EXPIRES = 24 * 3600  # the same for upload URLs that were given a longer life
DEFAULT_RESERVE = 256 * 1024 * 1024  # bytes of disk a load always leaves free
DEFAULT_STALE_SECONDS = 24 * 3600
MAX_PLAN_BYTES = 256 * 1024 * 1024
MAX_OUTPUT_FILES = 1000
CONCURRENCY = 4
ATTEMPTS = 3
TIMEOUT = 60.0
CHUNK = 1024 * 1024
DIRECTORY_PREFIX = "tessera-stage-"
ROOT_LOCK = ".tessera-stage.lock"  # in the scratch root; empty, and never removed
STOP_SECONDS = 10.0  # what a stopped job gets between SIGTERM and SIGKILL
RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_SESSION = re.compile(r"stg_[0-9a-f]{32}")
_SHA = re.compile(r"[0-9a-f]{64}")
_PART = r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}"
_PATH = re.compile(rf"{_PART}(/{_PART}){{0,15}}")
_LABEL = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_TIME = "%Y-%m-%dT%H:%M:%SZ"


class StagingError(Exception):
    """A refusal or failure with fixed text: a code, and never a URL."""

    def __init__(self, code: str, text: str):
        super().__init__(f"{code}: {text}")
        self.code = code


def check_path(path: Any) -> str:
    """A relative path of plain segments, or a ``StagingError``."""
    if not isinstance(path, str) or not _PATH.fullmatch(path):
        raise StagingError("path_invalid", "a file path is not a plain relative path")
    return path


def _malformed(why: str) -> StagingError:
    return StagingError("plan_invalid", why)


def _count(value: Any, what: str) -> int:
    if type(value) is not int or value < 0:
        raise _malformed(f"{what} is not a whole number of bytes")
    return value


def _sha(value: Any) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise _malformed("a sha256 is missing or malformed")
    return value


def _keys(value: Any, names: str, what: str) -> dict[str, Any]:
    """An object with exactly these keys, so nothing unexpected travels in a plan."""
    if not isinstance(value, dict) or set(value) != set(names.split()):
        raise _malformed(f"{what} does not have exactly the keys: {names}")
    return value


# -- the plan ------------------------------------------------------------------------------------


class SecretUrl:
    """A presigned URL that lives at most ``max_expires`` seconds. ``repr`` and ``str`` are
    redacted; ``reveal`` is for the request."""

    __slots__ = ("_url",)

    def __init__(self, url: Any, max_expires: int = MAX_EXPIRES):
        problem = not isinstance(url, str)
        if not problem:
            try:
                parts = urlsplit(url)
                host, _ = parts.hostname, parts.port
                query = dict(parse_qsl(parts.query))
                expires = query.get("X-Amz-Expires", "")
                loopback = parts.scheme == "http" and host in ("127.0.0.1", "localhost")
                problem = (
                    not (parts.scheme == "https" or loopback)
                    or not host
                    or "@" in parts.netloc
                    or not (expires.isascii() and expires.isdigit())
                    or not 1 <= int(expires) <= max_expires
                    or "X-Amz-Signature" not in query
                )
            except ValueError:
                problem = True
        if problem:
            raise _malformed("a URL is not an https presigned URL within its allowed lifetime")
        self._url = url

    def reveal(self) -> str:
        return self._url

    def __repr__(self) -> str:
        return "SecretUrl([redacted])"


@dataclass(frozen=True)
class Part:
    url: SecretUrl
    size: int
    sha256: str


@dataclass(frozen=True)
class PlannedFile:
    path: str
    size: int
    parts: tuple[Part, ...]  # in order; together they are the file


@dataclass(frozen=True)
class OutputSlots:
    urls: tuple[SecretUrl, ...]
    manifest_url: SecretUrl
    max_bytes: int
    expires_at: str  # the plan's own ``expires_at`` unless the uploads were given longer


@dataclass(frozen=True)
class Plan:
    session: str
    issued_at: str
    expires_at: str
    dataset: Mapping[str, str]
    dataset_sha256: str
    licence_labels: tuple[str, ...]
    files: tuple[PlannedFile, ...]
    outputs: OutputSlots | None
    _document: Mapping[str, Any] = field(repr=False, compare=False)

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.files)

    def expired(self, now: float) -> bool:
        """Whether the downloads are over. The uploads have their own end."""
        return now >= _epoch(self.expires_at)

    def outputs_expired(self, now: float) -> bool:
        return self.outputs is None or now >= _epoch(self.outputs.expires_at)

    def write(self, path: str | os.PathLike[str]) -> None:
        """Save the plan, URLs included, into a new file only its owner can read."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as handle:
            json.dump(self._document, handle, sort_keys=True)


def _epoch(text: Any) -> float:
    try:
        return datetime.strptime(text, _TIME).replace(tzinfo=UTC).timestamp()
    except (TypeError, ValueError):
        raise _malformed("a time is not like 2026-01-02T03:04:05Z") from None


def format_time(epoch: float) -> str:
    return datetime.fromtimestamp(int(epoch), UTC).strftime(_TIME)


def parse_plan(document: Any) -> Plan:
    """Check every field. An unknown key is refused, so a credential cannot ride along.

    ``outputs.expires_at`` is the one optional key: only a plan whose uploads outlive its
    downloads has it, and every other plan reads as it always did."""
    top = _keys(
        document,
        "format session issued_at expires_at dataset dataset_sha256 licence_labels files outputs",
        "the plan",
    )
    if top["format"] != PLAN_FORMAT:
        raise _malformed("unknown format")
    if not isinstance(top["session"], str) or not _SESSION.fullmatch(top["session"]):
        raise _malformed("the session id is malformed")
    if not 0 < _epoch(top["expires_at"]) - _epoch(top["issued_at"]) <= MAX_EXPIRES:
        raise _malformed("the plan must expire within one hour of its issue")
    dataset = _keys(top["dataset"], "kind id", "the dataset")
    if not all(isinstance(value, str) and len(value) <= 256 for value in dataset.values()):
        raise _malformed("the dataset is not named by text")
    labels = top["licence_labels"]
    if not isinstance(labels, list) or not all(
        isinstance(label, str) and _LABEL.fullmatch(label) for label in labels
    ):
        raise _malformed("the licence labels are malformed")
    if not isinstance(top["files"], list):
        raise _malformed("files is not a list")
    files = tuple(_planned_file(item) for item in top["files"])
    _check_tree([item.path for item in files])
    outputs = None
    if top["outputs"] is not None:
        names, until, lifetime = "urls manifest_url max_bytes", top["expires_at"], MAX_EXPIRES
        if isinstance(top["outputs"], dict) and "expires_at" in top["outputs"]:
            names, until = names + " expires_at", top["outputs"]["expires_at"]
            lifetime = int(_epoch(until) - _epoch(top["issued_at"]))
            if _epoch(until) < _epoch(top["expires_at"]) or lifetime > MAX_OUTPUT_EXPIRES:
                raise _malformed("the uploads must end with the downloads or later, within a day")
        given = _keys(top["outputs"], names, "outputs")
        if not isinstance(given["urls"], list) or not 1 <= len(given["urls"]) <= MAX_OUTPUT_FILES:
            raise _malformed(f"outputs needs 1 to {MAX_OUTPUT_FILES} URLs")
        outputs = OutputSlots(
            tuple(SecretUrl(url, lifetime) for url in given["urls"]),
            SecretUrl(given["manifest_url"], lifetime),
            _count(given["max_bytes"], "max_bytes"),
            until,
        )
    return Plan(
        session=top["session"],
        issued_at=top["issued_at"],
        expires_at=top["expires_at"],
        dataset=dict(dataset),
        dataset_sha256=_sha(top["dataset_sha256"]),
        licence_labels=tuple(labels),
        files=files,
        outputs=outputs,
        _document=document,
    )


def _planned_file(item: Any) -> PlannedFile:
    fields = _keys(item, "path size parts", "a file")
    path, size = check_path(fields["path"]), _count(fields["size"], "a file size")
    if not isinstance(fields["parts"], list) or not fields["parts"]:
        raise _malformed("a file has no parts")
    parts = []
    for part in fields["parts"]:
        values = _keys(part, "url size sha256", "a part")
        parts.append(
            Part(
                SecretUrl(values["url"]),
                _count(values["size"], "a part size"),
                _sha(values["sha256"]),
            )
        )
    if sum(part.size for part in parts) != size:
        raise _malformed("the parts of a file do not add up to its size")
    return PlannedFile(path, size, tuple(parts))


def _check_tree(paths: Sequence[str]) -> None:
    """No path twice, and no file where another path needs a directory."""
    files = set(paths)
    if len(files) != len(paths):
        raise _malformed("a file is listed twice")
    for path in paths:
        folders = path.split("/")[:-1]
        if any("/".join(folders[: n + 1]) in files for n in range(len(folders))):
            raise _malformed("a file is listed where another needs a directory")


def load_plan(path: str | os.PathLike[str]) -> Plan:
    try:
        if os.stat(path).st_size > MAX_PLAN_BYTES:
            raise _malformed("the file is too large")
        document = json.loads(Path(path).read_bytes())
    except OSError as error:
        raise StagingError("plan_unreadable", type(error).__name__) from None
    except (ValueError, RecursionError):
        # Not chained: a JSON error keeps the whole document, URLs included.
        document = None
    if document is None:
        raise _malformed("not JSON")
    return parse_plan(document)


# -- HTTP ----------------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would send a request, and for an upload the data, somewhere not planned."""

    def redirect_request(self, *_: Any) -> None:
        return None


def _request(method: str, url: SecretUrl, *, data: Any = None, headers: Mapping[str, str]) -> Any:
    """The open response, or ``_Failed``. Never raises or chains an error that holds the URL."""
    text = url.reveal()
    handlers: list[Any] = [_NoRedirect()]
    if text.startswith("http://"):
        handlers.append(urllib.request.ProxyHandler({}))  # loopback only: never through a proxy
    request = urllib.request.Request(text, data=data, headers=dict(headers), method=method)  # noqa: S310
    try:
        return urllib.request.build_opener(*handlers).open(request, timeout=TIMEOUT)
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
        failure = _Failed(f"HTTP {status}", status in RETRY_STATUSES, status)
    except (OSError, http.client.HTTPException, ValueError) as error:
        failure = _Failed(f"transport error ({type(error).__name__})", True, None)
    raise failure


class _Failed(Exception):
    def __init__(self, why: str, retryable: bool, status: int | None):
        super().__init__(why)
        self.why, self.retryable, self.status = why, retryable, status


def _retrying(call: Callable[[int], Any], sleep: Callable[[float], None]) -> Any:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return call(attempt)
        except _Failed as failure:
            if attempt == ATTEMPTS or not failure.retryable:
                raise
        sleep(0.5 * 2 ** (attempt - 1))
    raise AssertionError("unreachable")


# -- scratch directories -------------------------------------------------------------------------


def _scratch_root(root: str | os.PathLike[str]) -> Path:
    path = Path(root)
    if not path.is_absolute() or not path.is_dir():
        raise StagingError("scratch_root_invalid", "the scratch root must be an absolute directory")
    return path


def _session_directories(root: Path) -> list[Path]:
    """Real directories named for a session; nothing else under the root is ever touched."""
    return [
        path
        for path in sorted(root.glob(DIRECTORY_PREFIX + "*"))
        if _SESSION.fullmatch(path.name.removeprefix(DIRECTORY_PREFIX))
        and path.is_dir()
        and not path.is_symlink()
    ]


@contextlib.contextmanager
def _undisturbed() -> Iterator[None]:
    """Ignore SIGTERM: a second one must not cut a removal short. Only the main thread can."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)


@contextlib.contextmanager
def _root_locked(root: Path) -> Iterator[None]:
    """One load at a time checks the budget and claims its share of it."""
    fd = os.open(root / ROOT_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _used_bytes(directory: Path) -> int:
    total = 0
    for folder, _, names in os.walk(directory):
        for name in names:
            path = os.path.join(folder, name)
            if path != str(directory / ".lock"):
                with contextlib.suppress(FileNotFoundError):
                    total += os.lstat(path).st_size
    return total


def _claim(fd: int, size: int) -> None:
    """Record in a session's lock file what it may use, before it uses it."""
    os.ftruncate(fd, 0)
    os.pwrite(fd, str(size).encode(), 0)


def _claimed(directory: Path) -> int:
    try:
        return int((directory / ".lock").read_bytes()[:32])
    except (OSError, ValueError):
        return 0


def check_budget(
    need: int,
    root: Path,
    budget_bytes: int,
    *,
    reserve_bytes: int = DEFAULT_RESERVE,
    work_bytes: int = 0,
) -> None:
    """Refuse a load that, with ``work_bytes`` for what its job writes, does not fit the budget or
    would leave less than ``reserve_bytes`` of the disk free.

    Another session under the same root counts with what it claimed when it was loaded, or with
    what it uses if that is more. Nothing stops a job that writes more than its allowance."""
    for value in (budget_bytes, reserve_bytes, work_bytes):
        if type(value) is not int or value < 0:
            raise StagingError(
                "scratch_budget_invalid",
                "the budget, the reserve and the work allowance are whole numbers of bytes",
            )
    held = pending = 0  # pending: claimed by other sessions and not on the disk yet
    for directory in _session_directories(root):
        used, claimed = _used_bytes(directory), _claimed(directory)
        held += max(used, claimed)
        pending += max(0, claimed - used)
    wanted = f"the slice is {need} bytes, the work allowance {work_bytes}"
    if need + work_bytes + held > budget_bytes:
        raise StagingError(
            "scratch_budget_exceeded",
            f"{wanted} and other sessions hold {held}; the budget is {budget_bytes}. "
            "Select fewer files, or raise the budget",
        )
    free = shutil.disk_usage(root).free
    if need + work_bytes + pending + reserve_bytes > free:
        raise StagingError(
            "scratch_disk_full",
            f"{wanted}; {free} are free, of which other sessions may still use {pending} and "
            f"{reserve_bytes} must stay free",
        )


def _remove(directory: Path) -> None:
    try:
        shutil.rmtree(directory)
        return
    except FileNotFoundError:
        if not directory.exists():
            return
    except OSError:
        pass
    # A job may have left directories it made read-only.
    for folder, _, _ in os.walk(directory):
        with contextlib.suppress(OSError):
            os.chmod(folder, 0o700)
    shutil.rmtree(directory, ignore_errors=True)
    if directory.exists():
        raise StagingError("evict_failed", f"{directory.name} could not be removed completely")


def _lock(directory: Path) -> int | None:
    """The session's lock, or None when a live process holds it."""
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    fd = os.open(directory / ".lock", flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


@_undisturbed()
def evict(scratch_root: str | os.PathLike[str], session: str) -> bool:
    """Remove one session's scratch. False when there is none; refused while a process that
    loaded it is still running."""
    root = _scratch_root(scratch_root)
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise StagingError("session_invalid", "a session id is stg_ and 32 hex digits")
    directory = root / (DIRECTORY_PREFIX + session)
    if directory not in _session_directories(root):
        return False
    fd = _lock(directory)
    if fd is None:
        raise StagingError("scratch_in_use", "a running process holds this session")
    try:
        _remove(directory)
    finally:
        os.close(fd)
    return True


def sweep(
    scratch_root: str | os.PathLike[str],
    *,
    older_than: float = DEFAULT_STALE_SECONDS,
    now: Callable[[], float] = time.time,
) -> list[str]:
    """Remove sessions that no process holds and that were loaded, or kept by a ``run`` that
    could not publish, more than ``older_than`` seconds ago. Their results go too."""
    removed = []
    for directory in _session_directories(_scratch_root(scratch_root)):
        lock = directory / ".lock"
        try:
            made = (lock if lock.exists() else directory).stat().st_mtime
            if now() - made <= older_than:
                continue
            fd = _lock(directory)
        except FileNotFoundError:  # another sweep got there first
            continue
        if fd is None:
            continue
        try:
            _remove(directory)
        finally:
            os.close(fd)
        removed.append(directory.name.removeprefix(DIRECTORY_PREFIX))
    return removed


@dataclass
class Session:
    """One loaded plan: inputs under ``data``, results to publish under ``out``."""

    plan: Plan
    scratch_root: Path
    directory: Path
    _lock_fd: int | None = field(repr=False)

    @property
    def data(self) -> Path:
        return self.directory / "data"

    @property
    def out(self) -> Path:
        return self.directory / "out"

    def release(self) -> None:
        """Keep the files but let another process publish or evict them."""
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    @_undisturbed()
    def evict(self) -> bool:
        if self._lock_fd is None:
            return evict(self.scratch_root, self.plan.session)
        try:  # under the lock we hold, so no sweep or publish can come between
            if self.directory not in _session_directories(self.scratch_root):
                return False
            _remove(self.directory)
            return True
        finally:
            self.release()

    def has_results(self) -> bool:
        return any(path.is_symlink() or not path.is_dir() for path in self.out.rglob("*"))

    @_undisturbed()
    def keep_results(self) -> None:
        """Remove everything but ``out`` and let another process publish or evict that."""
        try:
            for path in self.directory.iterdir():
                if path.name in ("out", ".lock"):
                    continue
                if path.is_dir() and not path.is_symlink():
                    _remove(path)
                else:
                    path.unlink()
            if self._lock_fd is not None:
                _claim(self._lock_fd, 0)  # the rest of the claim is free; a sweep's age restarts
        finally:
            self.release()

    def publish(self, **options: Any) -> dict[str, Any]:
        return publish(self.plan, self.out, **options)


# -- load ----------------------------------------------------------------------------------------


def hydrate(
    plan: Plan,
    scratch_root: str | os.PathLike[str],
    *,
    budget_bytes: int,
    reserve_bytes: int = DEFAULT_RESERVE,
    work_bytes: int = 0,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> Session:
    """Load the plan's files, every byte checked against its sha256. Nothing of a failed load
    stays. Prefer ``staged``, which also removes a finished one.

    ``work_bytes`` is what the job will write, results included (``check_budget``). Every load
    first sweeps sessions older than a day that no process holds."""
    root = _scratch_root(scratch_root)
    if plan.expired(now()):
        raise StagingError("plan_expired", "the plan's URLs have expired; ask for a new plan")
    sweep(root, now=now)
    directory = root / (DIRECTORY_PREFIX + plan.session)
    with _root_locked(root):
        if os.path.lexists(directory):
            raise StagingError("scratch_exists", "this plan is already loaded here")
        check_budget(
            plan.total_bytes,
            root,
            budget_bytes,
            reserve_bytes=reserve_bytes,
            work_bytes=work_bytes,
        )
        directory.mkdir(mode=0o700)
        try:
            lock = _lock(directory)
        except FileNotFoundError:
            lock = None
        if lock is None:  # an unload got in first; the directory is its to remove
            raise StagingError("scratch_in_use", "another process took this session's scratch")
        session = Session(plan, root, directory, lock)
        try:
            _claim(lock, plan.total_bytes + work_bytes)
        except BaseException:
            session.evict()
            raise
    try:
        session.data.mkdir()
        session.out.mkdir()
        stop = threading.Event()

        def fetch(item: PlannedFile) -> None:
            try:
                _fetch(item, session.data / item.path, stop, sleep)
            except BaseException:
                stop.set()  # the other downloads are for nothing now
                raise

        with ThreadPoolExecutor(CONCURRENCY) as pool:
            try:
                running = [pool.submit(fetch, item) for item in plan.files]
                for done in running:
                    done.result()
            except BaseException:
                stop.set()
                pool.shutdown(wait=True, cancel_futures=True)
                # Report what went wrong, not a download that was stopped because of it.
                for done in running:
                    if done.done() and not done.cancelled():
                        error = done.exception()
                        if isinstance(error, StagingError) and error.code != "load_stopped":
                            raise error from None
                raise
    except BaseException:
        session.evict()
        raise
    return session


def _fetch(
    item: PlannedFile, target: Path, stop: threading.Event, sleep: Callable[[float], None]
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial~")  # "~" is in no planned path
    with partial.open("xb") as handle:
        for part in item.parts:
            start = handle.tell()

            def receive(_attempt: int, part: Part = part, start: int = start) -> None:
                handle.seek(start)
                handle.truncate()
                _receive(item.path, part, handle, stop)

            try:
                _retrying(receive, sleep)
            except _Failed as failure:
                why = f"{item.path}: {failure.why}"
                if failure.status == 403:
                    why += " (the URL has expired or was refused)"
                raise StagingError("load_failed", why) from None
    partial.chmod(0o400)
    os.replace(partial, target)


def _receive(path: str, part: Part, handle: Any, stop: threading.Event) -> None:
    digest, size = hashlib.sha256(), 0
    with _request("GET", part.url, headers={"Accept-Encoding": "identity"}) as response:
        while True:
            if stop.is_set():
                raise StagingError("load_stopped", "another download failed")
            try:
                chunk = response.read(CHUNK)
            except (OSError, http.client.HTTPException) as error:
                why = f"transport error ({type(error).__name__})"
                raise _Failed(why, True, None) from None
            if not chunk:
                break
            size += len(chunk)
            if size > part.size:
                break
            digest.update(chunk)
            handle.write(chunk)
    if size < part.size:
        raise _Failed("the download ended early", True, None)
    if size != part.size or digest.hexdigest() != part.sha256:
        raise StagingError("digest_mismatch", f"{path}: the bytes are not the ones in the manifest")


@contextlib.contextmanager
def staged(
    plan: Plan, scratch_root: str | os.PathLike[str], *, budget_bytes: int, **options: Any
) -> Iterator[Session]:
    """``hydrate``, then always evict: after success, an exception or an interrupt. Results go
    too, so publish inside the block, and handle a failed publish there."""
    session = hydrate(plan, scratch_root, budget_bytes=budget_bytes, **options)
    try:
        yield session
    finally:
        session.evict()


# -- publish -------------------------------------------------------------------------------------


def _hash(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _output_files(out: Path) -> Iterator[Path]:
    for path in sorted(out.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise StagingError("output_invalid", "a result is a link or a special file")
        if path.is_file():
            yield path


def publish(
    plan: Plan,
    out: str | os.PathLike[str],
    *,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Upload every file under ``out`` and then a manifest of their sha256.

    What counts is the upload URLs' own end (``Plan.outputs_expired``), not the downloads'.
    The upload URLs only create objects. The results count once the control side has read them
    back, compared each sha256 and accepted them (``plans.accept_outputs``)."""
    if plan.outputs is None:
        raise StagingError("publish_not_planned", "the plan has no upload URLs")
    root, listed = Path(out), []
    for path in _output_files(root):
        digest, size = _hash(path)
        name = check_path(path.relative_to(root).as_posix())
        listed.append({"path": name, "sha256": digest, "size": size, "slot": len(listed)})
    total = sum(item["size"] for item in listed)
    if not listed:
        raise StagingError("output_missing", "there is no result to publish")
    if len(listed) > len(plan.outputs.urls) or total > plan.outputs.max_bytes:
        raise StagingError(
            "output_too_large",
            f"{len(listed)} files of {total} bytes; the plan allows {len(plan.outputs.urls)} "
            f"files of {plan.outputs.max_bytes} bytes together",
        )
    manifest = {
        "dataset_sha256": plan.dataset_sha256,
        "files": listed,
        "format": OUTPUTS_FORMAT,
        "session": plan.session,
    }
    for item in listed:
        if plan.outputs_expired(now()):
            break
        url = plan.outputs.urls[item["slot"]]
        with (root / item["path"]).open("rb") as handle:
            _upload(item["path"], url, handle, item["size"], sleep)
    if plan.outputs_expired(now()):
        raise StagingError("plan_expired", "the upload URLs have expired; ask for new ones")
    body = json.dumps(manifest, sort_keys=True).encode()
    _upload("the manifest", plan.outputs.manifest_url, body, len(body), sleep)
    return {**manifest, "bytes": total}


def _upload(
    name: str, url: SecretUrl, body: Any, size: int, sleep: Callable[[float], None]
) -> None:
    headers = {
        "Content-Length": str(size),
        "Content-Type": "application/octet-stream",
        "If-None-Match": "*",  # part of the signature: the URL cannot replace an object
    }

    def send(attempt: int) -> None:
        if hasattr(body, "seek"):
            body.seek(0)
        try:
            _request("PUT", url, data=body, headers=headers).close()
        except _Failed as failure:
            # After a lost reply our own first attempt may be there; the control side checks.
            if failure.status != 412 or attempt == 1:
                raise

    try:
        _retrying(send, sleep)
    except _Failed as failure:
        code = "output_exists" if failure.status == 412 else "publish_failed"
        raise StagingError(code, f"{name}: {failure.why}") from None


# -- command line --------------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tessera_storage_cloudflare_r2.staging",
        description="Load a staging plan into scratch, run a job on it, publish and unload.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, text: str, *, plan: bool = False, load: bool = False) -> Any:
        sub = commands.add_parser(name, help=text, description=text)
        sub.add_argument("--scratch-root", required=True, help="an absolute directory")
        if plan:
            sub.add_argument("--plan", required=True, help="the staging plan file")
        if load:
            sub.add_argument("--budget-bytes", required=True, type=int)
            sub.add_argument("--reserve-bytes", type=int, default=DEFAULT_RESERVE)
            sub.add_argument(
                "--work-bytes", type=int, default=0, help="what the job itself will write"
            )
        return sub

    run = command("run", "load, run a command, publish and unload", plan=True, load=True)
    run.add_argument("--no-publish", action="store_true", help="do not upload results")
    run.add_argument("argv", nargs=argparse.REMAINDER, help="-- and the command")
    command("load", "load and keep the scratch; unload it yourself", plan=True, load=True)
    command("publish", "upload the results of a loaded session", plan=True)
    unload = command("unload", "remove one session's scratch")
    unload.add_argument("--session", required=True)
    clean = command("sweep", "remove scratch that stopped sessions left")
    clean.add_argument("--older-than-hours", type=float, default=DEFAULT_STALE_SECONDS / 3600)
    return parser


def _stop_job(child: subprocess.Popen[Any]) -> None:
    """The job and every process it started in its group: none may outlive the scratch."""

    def signal_group(signum: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signum)

    if child.poll() is None:  # interrupted: let it stop by itself first
        signal_group(signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(STOP_SECONDS)
    signal_group(signal.SIGKILL)
    child.wait()


def _job(argv: Sequence[str], session: Session) -> int:
    environment = {
        **os.environ,
        "TESSERA_STAGE_DATA": str(session.data),
        "TESSERA_STAGE_OUT": str(session.out),
    }
    # Its own output goes to stderr: stdout is this command's one line of JSON.
    child = subprocess.Popen(  # noqa: S603
        argv, env=environment, stdout=sys.stderr, start_new_session=True
    )
    try:
        return child.wait()
    finally:
        _stop_job(child)


def _run(arguments: argparse.Namespace, plan: Plan) -> tuple[int, dict[str, Any]]:
    """Scratch goes in every case but one: the job succeeded and its results could not be
    published. Then they are kept, since they may have cost hours. What a failed job wrote is
    partial, and goes."""
    argv = arguments.argv[1:] if arguments.argv[:1] == ["--"] else arguments.argv
    if not argv:
        raise StagingError("command_missing", "give the command to run after --")
    if not arguments.no_publish and plan.outputs is None:
        raise StagingError("publish_not_planned", "the plan has no upload URLs; use --no-publish")
    session = hydrate(
        plan,
        arguments.scratch_root,
        budget_bytes=arguments.budget_bytes,
        reserve_bytes=arguments.reserve_bytes,
        work_bytes=arguments.work_bytes,
    )
    report: dict[str, Any] = {"session": plan.session}
    publishing = False
    try:
        code = report["exit_code"] = _job(argv, session)
        publishing = code == 0 and not arguments.no_publish
        if publishing:
            report["published"] = session.publish()
    except BaseException as error:
        if not publishing or not session.has_results():
            session.evict()
            raise
        report |= _kept(session, error)
        if isinstance(error, (StagingError, OSError)):
            return 2, report
        print(json.dumps(report, sort_keys=True), flush=True)  # interrupted: still say where
        raise
    session.evict()
    report["evicted"] = True
    return (code if 0 <= code <= 255 else 1), report


def _kept(session: Session, error: BaseException) -> dict[str, Any]:
    detail = str(error) if isinstance(error, StagingError) else type(error).__name__
    report = {
        "error": error.code if isinstance(error, StagingError) else "publish_failed",
        "detail": detail,
        "evicted": False,
        "out": str(session.out),
        "note": "The results are kept in out. Publish them with renewed URLs (renew_outputs on "
        "the control side, then the publish command), then unload the session.",
    }
    try:
        session.keep_results()
    except (StagingError, OSError):
        report["note"] += " Some of the inputs could not be removed; unload removes them too."
    return report


def _dispatch(arguments: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    root = arguments.scratch_root
    if arguments.command == "unload":
        return 0, {"session": arguments.session, "evicted": evict(root, arguments.session)}
    if arguments.command == "sweep":
        return 0, {"evicted": sweep(root, older_than=arguments.older_than_hours * 3600)}
    plan = load_plan(arguments.plan)
    if arguments.command == "run":
        return _run(arguments, plan)
    if arguments.command == "publish":
        out = _scratch_root(root) / (DIRECTORY_PREFIX + plan.session) / "out"
        if not out.is_dir():
            raise StagingError("session_missing", "this plan's session is not loaded here")
        fd = _lock(out.parent)  # so that no sweep or unload removes what is being sent
        if fd is None:
            raise StagingError("scratch_in_use", "a running process holds this session")
        try:
            return 0, {"published": publish(plan, out)}
        finally:
            os.close(fd)
    session = hydrate(
        plan,
        root,
        budget_bytes=arguments.budget_bytes,
        reserve_bytes=arguments.reserve_bytes,
        work_bytes=arguments.work_bytes,
    )
    session.release()
    return 0, {
        "session": plan.session,
        "data": str(session.data),
        "out": str(session.out),
        "bytes": plan.total_bytes,
    }


def main(argv: Iterable[str] | None = None) -> int:
    arguments = _parser().parse_args(None if argv is None else list(argv))

    def stop(signum: int, _frame: Any) -> None:
        signal.signal(signum, signal.SIG_IGN)  # once is enough: the cleanup must finish
        raise SystemExit(128 + signum)  # unwinds through the cleanup

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        code, report = _dispatch(arguments)
    except StagingError as error:
        print(json.dumps({"error": error.code, "detail": str(error)}), file=sys.stderr)
        return 2
    except OSError as error:
        detail = type(error).__name__
        print(json.dumps({"error": "io_error", "detail": detail}), file=sys.stderr)
        return 2
    finally:
        signal.signal(signal.SIGTERM, previous)
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())

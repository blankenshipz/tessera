"""Stop, start and health-wait steps for the deploy upgrade (no shell, no secrets)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from . import deploy_venv_identity

Runner = Callable[[list[str], int], tuple[int, str]]
# What a service says about itself beside its configured health check; None: nothing to add.
OwnCheck = Callable[[Any], tuple[bool, str] | None]

HEALTH_SCHEMA = "tessera.service-health.v1"
MAX_OUTPUT_CHARS = 2000
MAX_HEALTH_FILE_BYTES = 64 * 1024
POLL_INTERVAL_SECONDS = 2.0


class HealthLike(Protocol):
    kind: str
    path: str
    max_age_seconds: float
    url: str
    timeout_seconds: float


class ServiceLike(Protocol):
    name: str
    restart_argv: Sequence[str]
    stop_argv: Sequence[str] | None
    health: HealthLike
    health_wait_seconds: float
    command_timeout_seconds: int


@dataclass(frozen=True)
class VenvResult:
    venv: str
    services: tuple[str, ...]
    ok: bool
    version: str | None
    error_class: str | None
    seconds: float
    # One row per optional workspace package that was reinstalled, installed or left out.
    packages: tuple[dict[str, Any], ...] = ()
    # What ``pip check`` says about those packages (a dependency the release added, for example).
    unmet: tuple[str, ...] = ()
    # With ``content_mismatch``: the files that differ, when they can be named.
    mismatch: deploy_venv_identity.Mismatch | None = None


@dataclass(frozen=True)
class StepResult:
    step: str
    name: str
    ok: bool
    seconds: float
    detail: str


def default_runner(argv: list[str], timeout: int) -> tuple[int, str]:
    """Run a fixed argv without a shell and with only PATH in the environment."""
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}
    try:
        completed = subprocess.run(  # noqa: S603
            argv,
            capture_output=True,
            timeout=timeout,
            check=False,
            shell=False,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as error:
        return 127, type(error).__name__
    output = (completed.stdout or b"") + (completed.stderr or b"")
    return completed.returncode, output.decode("utf-8", "replace")[:MAX_OUTPUT_CHARS]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _default_opener() -> Any:
    # An explicit empty ProxyHandler overrides the environment-derived default one.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _read_health_file(path: str) -> Any:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError("not a regular file")
        data = handle.read(MAX_HEALTH_FILE_BYTES + 1)
    if len(data) > MAX_HEALTH_FILE_BYTES:
        raise ValueError("oversized")
    return json.loads(data)


def _probe_file(
    health: HealthLike, now: Callable[[], float], not_before: float | None = None
) -> tuple[bool, str]:
    try:
        doc = _read_health_file(health.path)
        schema, state = doc.get("schema"), doc.get("state")
        written = float(doc["last_loop_at"])
        age = abs(now() - written)
        limit = float(health.max_age_seconds)
    except Exception as error:
        return False, f"unreadable health file ({type(error).__name__})"
    if schema != HEALTH_SCHEMA:
        return False, "unexpected health schema"
    if state != "running":
        return False, "service not running"
    if age > limit:
        return False, f"stale health file (age {age:.0f}s)"
    # A fresh file written by the process this run just replaced proves nothing: the new
    # process must have written it at or after the restart.
    if not_before is not None and written < not_before:
        return False, "health file predates the restart"
    return True, "healthy"


def _probe_http(health: HealthLike, opener: Any) -> tuple[bool, str]:
    try:
        active = opener if opener is not None else _default_opener()
        request = urllib.request.Request(health.url, method="GET")  # noqa: S310
        with active.open(request, timeout=health.timeout_seconds) as response:
            status = int(response.status)
    except urllib.error.HTTPError as error:
        return False, f"http status {error.code}"
    except Exception as error:
        return False, f"http probe failed ({type(error).__name__})"
    if 200 <= status < 300:
        return True, "healthy"
    return False, f"http status {status}"


def probe_health(
    health: HealthLike,
    *,
    now: Callable[[], float] = time.time,
    opener: Any = None,
    not_before: float | None = None,
) -> tuple[bool, str]:
    """Return (healthy, short reason); never includes file or response content.

    ``not_before`` (wall-clock seconds) is the restart time: a health file whose
    ``last_loop_at`` is earlier was written by the old process and does not count."""
    if health.kind == "file":
        return _probe_file(health, now, not_before)
    if health.kind == "http":
        return _probe_http(health, opener)
    return False, "unknown health kind"


def _run(runner: Runner, argv: Sequence[str], timeout: int) -> tuple[int, str]:
    try:
        return runner(list(argv), timeout)
    except Exception as error:
        return 127, type(error).__name__


def stop_services(
    services: Sequence[ServiceLike],
    runner: Runner,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> list[StepResult]:
    """Stop services in reverse order; every stop is attempted even after a failure."""
    results: list[StepResult] = []
    for service in reversed(list(services)):
        if not service.stop_argv:
            continue
        started = clock()
        code, _ = _run(runner, service.stop_argv, service.command_timeout_seconds)
        results.append(
            StepResult(
                "stop",
                service.name,
                code == 0,
                round(clock() - started, 3),
                f"exit {code}",
            )
        )
    return results


def start_services(
    services: Sequence[ServiceLike],
    runner: Runner,
    *,
    probe: Callable[..., tuple[bool, str]] = probe_health,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    tolerate: Collection[str] = (),
    skip_first_restart: bool = False,
    first_not_before: float | None = None,
    own_check: OwnCheck | None = None,
    down: Callable[[ServiceLike], str | None] | None = None,
) -> list[StepResult]:
    """Restart in order, waiting for health; stop at the first failure.

    The probe is called as ``probe(health, not_before=restart_wall_time)``. A health failure
    of a service named in ``tolerate`` is recorded (not ok) and the next service is started
    anyway; a restart failure always stops. ``skip_first_restart`` waits for the first
    service's health without restarting it (a resumed ``health:<name>`` step); its health file
    must then be written at or after ``first_not_before`` (wall-clock seconds). ``own_check``
    and ``down`` are those of ``wait_healthy``."""
    results: list[StepResult] = []
    for position, service in enumerate(services):
        started = clock()
        if skip_first_restart and position == 0:
            restarted_at = first_not_before
        else:
            restarted_at = wall()
            code, _ = _run(runner, service.restart_argv, service.command_timeout_seconds)
            ok = code == 0
            results.append(
                StepResult("restart", service.name, ok, round(clock() - started, 3), f"exit {code}")
            )
            if not ok:
                return results
        result = wait_healthy(
            service,
            probe=probe,
            sleep=sleep,
            clock=clock,
            not_before=restarted_at,
            own_check=own_check,
            down=down,
        )
        results.append(result)
        if not result.ok and service.name not in tolerate:
            return results
    return results


def wait_healthy(
    service: ServiceLike,
    *,
    probe: Callable[..., tuple[bool, str]] = probe_health,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    not_before: float | None = None,
    own_check: OwnCheck | None = None,
    down: Callable[[ServiceLike], str | None] | None = None,
) -> StepResult:
    """Wait up to the service's ``health_wait_seconds`` for a healthy probe made with
    ``not_before`` (wall-clock seconds); the ``health`` step result. When ``own_check`` answers
    for the service, that answer must be good too: the configured check may ask another one.
    ``down`` then says why a service that passed both is not up after all, or None."""
    waited_from = clock()
    while True:
        healthy, reason = probe(service.health, not_before=not_before)
        own = own_check(service) if healthy and own_check is not None else None
        if own is not None:
            healthy, reason = own[0], f"{reason}; {own[1]}" if own[0] else own[1]
        elapsed = clock() - waited_from
        if healthy:
            problem = None if down is None else down(service)
            elapsed = clock() - waited_from
            return StepResult(
                "health", service.name, problem is None, round(elapsed, 3), problem or reason
            )
        if elapsed >= service.health_wait_seconds:
            detail = f"not healthy within {service.health_wait_seconds:g}s: {reason}"
            return StepResult("health", service.name, False, round(elapsed, 3), detail)
        sleep(POLL_INTERVAL_SECONDS)


# ``python -c`` puts the working directory first on the path; it is dropped so that metadata lying
# there cannot answer for the venv.
_VERSION_CODE = (
    "import sys;sys.path=[p for p in sys.path if p];"
    "import importlib.metadata as m;print(m.version('tessera-control'))"
)


def venv_python(venv: str) -> str:
    return os.path.join(venv, "bin", "python")


def _error_class(code: int, output: str) -> str:
    if code == 124:
        return "timeout"
    if code == 127:
        return output if output.isidentifier() else "OSError"
    return "pip_failed"


def _install(
    runner: Runner, python: str, source: str, timeout: int, *options: str
) -> tuple[int, str]:
    argv = [python, "-m", "pip", "install", "--no-input", "--disable-pip-version-check"]
    return _run(runner, [*argv, *options, source], timeout)


def install_service_venvs(
    services: Sequence[Any],
    source: str,
    runner: Runner,
    *,
    timeout: int,
    expected_version: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    venv_of: Callable[[Any], str | None] = lambda service: getattr(service, "venv", None),
    packages_root: str | None = None,
    extra_packages: Sequence[str] = (),
) -> list[VenvResult]:
    """Reinstall the release into each distinct service venv; stop at the first failure.

    Success needs a clean pip exit, the venv's own interpreter to report the installed
    version (which must equal ``expected_version`` when that is known) and the installed files
    to match ``source`` (``deploy_venv_identity``). pip skips a wheel whose version is already
    installed, whatever it contains, so a wheel that does not match is installed once more with
    ``--force-reinstall`` (without dependencies: the first install resolved them).

    Then every optional workspace package (``packages/*``) the venv already has is reinstalled
    from the same release, with those named in ``extra_packages``; no other one is ever added.
    They come from ``source`` when it is a checkout with packages, else from ``packages_root``.

    A checkout is installed from one temporary copy without its stale ``build/`` output, and
    compared with the checkout itself. When it cannot be copied nothing is installed and the
    first venv fails with ``source_copy_failed``."""
    owners: dict[str, list[str]] = {}
    for service in services:
        venv = venv_of(service)
        if venv:
            owners.setdefault(venv, []).append(service.name)
    if not owners:
        return []
    started = clock()
    checkout = source
    if packages_root is not None and not os.path.isdir(os.path.join(source, "packages")):
        checkout = packages_root
    try:
        packages = _Packages(
            deploy_venv_identity.workspace_packages(checkout), checkout, tuple(extra_packages)
        )
        with deploy_venv_identity.clean_source(source) as build_source:
            if checkout == source or not packages.wanted_in(owners):
                return _install_each(
                    owners, source, build_source, runner, timeout, expected_version, clock,
                    packages, build_source,
                )  # fmt: skip
            with deploy_venv_identity.clean_source(checkout) as build_checkout:
                return _install_each(
                    owners, source, build_source, runner, timeout, expected_version, clock,
                    packages, build_checkout,
                )  # fmt: skip
    except deploy_venv_identity.SourceCopyError:
        venv, names = next(iter(owners.items()))
        error = deploy_venv_identity.SOURCE_COPY_FAILED
        return [VenvResult(venv, tuple(names), False, None, error, round(clock() - started, 3))]


@dataclass(frozen=True)
class _Packages:
    """The release's optional packages and the ones the plan adds."""

    known: dict[str, deploy_venv_identity.WorkspacePackage]
    checkout: str
    extra: tuple[str, ...]

    def wanted_in(self, venvs: Iterable[str]) -> bool:
        return bool(self.extra) or any(
            deploy_venv_identity.installed_distributions(venv) for venv in venvs
        )


def _install_packages(
    venv: str, packages: _Packages, build_checkout: str, runner: Runner, timeout: int
) -> tuple[list[dict[str, Any]], str | None, list[str], deploy_venv_identity.Mismatch | None]:
    """Reinstall the optional packages of one venv in one pip call:
    ``(rows, error, unmet, files that differ)``.

    ``--no-deps`` keeps the call to exactly the named packages; what ``pip check`` then says
    about them is returned and does not fail the install. An editable install is replaced by an
    ordinary one, so the service runs the release and not a directory that may move on."""
    installed = deploy_venv_identity.installed_distributions(venv)
    rows: list[dict[str, Any]] = []
    for name in sorted({*installed, *packages.extra}):
        known = packages.known.get(name)
        row: dict[str, Any] = {
            "name": name,
            "version": None if known is None else known.version,
            "action": "reinstalled" if name in installed else "installed",
            "was_editable": installed.get(name, False),
            "ok": True,
            "error_class": None,
        }
        if known is None:
            row["action"] = "not_in_release"  # someone else's package, or one since removed
            if name in packages.extra:
                row.update(ok=False, error_class="package_unknown")
        rows.append(row)
    chosen = [row for row in rows if row["name"] in packages.known]
    unknown = next((row["error_class"] for row in rows if not row["ok"]), None)
    if unknown is not None or not chosen:
        return rows, unknown, [], None
    python = venv_python(venv)
    paths = []
    for row in chosen:
        inside = os.path.relpath(packages.known[row["name"]].path, packages.checkout)
        paths.append(os.path.join(build_checkout, inside))
    options = ["--force-reinstall", "--no-deps", *paths[:-1]]
    code, out = _install(runner, python, paths[-1], timeout, *options)
    failed = None if code == 0 else _error_class(code, out)
    differing = []
    for row in chosen:
        error, found = failed, None
        if error is None:
            error, found = deploy_venv_identity.package_check(venv, packages.known[row["name"]])
        if error is not None:
            row.update(ok=False, error_class=error)
        if found is not None:
            differing.append(found)
    error = next((row["error_class"] for row in chosen if not row["ok"]), None)
    if error is not None:
        return rows, error, [], deploy_venv_identity.Mismatch.joined(differing)
    code, out = _run(runner, [python, "-m", "pip", "check"], 120)
    names = {row["name"] for row in chosen}
    unmet = [
        line.strip()[:200]
        for line in (out.splitlines() if code != 0 else [])
        if line.split(" ", 1)[0].lower() in names
    ]
    return rows, None, unmet, None


def _install_each(
    owners: dict[str, list[str]],
    source: str,
    build_source: str,
    runner: Runner,
    timeout: int,
    expected_version: str | None,
    clock: Callable[[], float],
    packages: _Packages,
    build_checkout: str,
) -> list[VenvResult]:
    """Install ``build_source`` into each venv and compare the result with ``source``."""
    results: list[VenvResult] = []
    for venv, names in owners.items():
        started = clock()
        python = venv_python(venv)
        code, out = _install(runner, python, build_source, timeout)
        version: str | None = None
        error: str | None = None if code == 0 else _error_class(code, out)
        mismatch: deploy_venv_identity.Mismatch | None = None
        if error is None:
            code, out = _run(runner, [python, "-c", _VERSION_CODE], 60)
            version = out.strip() if code == 0 and out.strip() else None
            if version is None:
                error = "version_unreadable"
            elif expected_version is not None and version != expected_version:
                error = "version_mismatch"
            else:
                error, mismatch = deploy_venv_identity.content_check(venv, source)
                if error == deploy_venv_identity.CONTENT_MISMATCH and os.path.isfile(source):
                    code, out = _install(
                        runner, python, build_source, timeout, "--force-reinstall", "--no-deps"
                    )
                    error, mismatch = (
                        deploy_venv_identity.content_check(venv, source)
                        if code == 0
                        else (_error_class(code, out), None)
                    )
        rows: list[dict[str, Any]] = []
        unmet: list[str] = []
        if error is None:
            rows, error, unmet, mismatch = _install_packages(
                venv, packages, build_checkout, runner, timeout
            )
        seconds = round(clock() - started, 3)
        results.append(
            VenvResult(
                venv,
                tuple(names),
                error is None,
                version,
                error,
                seconds,
                tuple(rows),
                tuple(unmet),
                mismatch,
            )  # fmt: skip
        )
        if error is not None:
            break
    return results

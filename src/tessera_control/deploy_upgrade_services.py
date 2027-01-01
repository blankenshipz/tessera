"""The parts of ``deploy-upgrade`` that tie a restart to the installed release.

* ``preflight``: before anything is stopped, refuse a plan that would restart a service from a
  virtualenv that does not hold the release, that would leave another running service on code
  the plan replaces, or whose install would fail (``deploy_install_preflight``).
* ``refresh_agent_manifest``: after the install and before the restart, write the agent host's
  copy of the platform manifest with the installed release. With an older copy the host refuses to
  start (``catalog_digest_mismatch``).
  The host also refuses a file that root does not own or that others can write, so the file is
  left root-owned, and one that cannot be is reported before the restart.
* ``agent_host_down``: after its restart, the agent host's unit must still be active a moment later.
* ``verify``: after the restart, every service process must have started after the newest installed
  file of its virtualenv (or of the checkout an editable install imports from) was written.

Nothing here restarts a service.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import deploy_install_preflight, deploy_services, deploy_venv_identity
from . import deploy_service_state as service_state
from .deploy_service_state import Inspector
from .trusted_files import OTHERS_WRITE, OWNER, trust_problem

# The one owner the agent host's service trusts for its files: root.
MANIFEST_OWNER = 0
MANIFEST_TIMEOUT_SECONDS = 300
# How long the agent host must stay up after its start. It checks its files, its credential and its
# tools first, and exits within seconds when it refuses one.
SETTLE_SECONDS = 10
SETTLE_POLL_SECONDS = 2
MAX_MANIFEST_BYTES = 32 * 1024 * 1024


@dataclass
class Findings:
    blocking: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def release_source(plan: Any) -> str:
    """The release this plan deploys: what it installs, else its checkout."""
    return plan.release_source or str(Path.cwd())


def packages_root(plan: Any) -> str:
    """The checkout whose ``packages/`` are this release's (a wheel carries none)."""
    return plan.repo_root or str(Path.cwd())


def _canonical(path: str) -> str:
    return os.path.realpath(path)


def _workspace(plan: Any) -> str:
    """The checkout the optional packages of this plan come from."""
    source = release_source(plan)
    return source if os.path.isdir(os.path.join(source, "packages")) else packages_root(plan)


def release_error(plan: Any, venv: str) -> str | None:
    """Why the venv, or the checkout its editable install imports, is not this release (core and
    the optional packages it has)."""
    source = release_source(plan)
    editable = deploy_venv_identity.editable_install(venv)
    if editable is not None and editable.root is not None:
        error, found = deploy_venv_identity.editable_check(editable.root, source)
    else:
        error, found = deploy_venv_identity.content_check(venv, source)
    if error is not None:
        return error if found is None else f"{error}: {found.text()}"
    try:
        stale = deploy_venv_identity.stale_packages(
            venv, _workspace(plan), follow_editable=editable is not None
        )
    except deploy_venv_identity.SourceCopyError:
        return deploy_venv_identity.SOURCE_UNREADABLE
    return f"older optional packages: {', '.join(stale)}" if stale else None


def preflight(plan: Any, inspector: Inspector) -> Findings:
    """What stops this plan from ending with every service on the release."""
    found = Findings()
    _check_packages(plan, found)
    found.blocking.extend(
        deploy_install_preflight.problems(plan, _workspace(plan), inspector.query)
    )
    manifest = plan.agent_manifest if isinstance(plan.agent_manifest, str) else None
    if service_state.managed(plan):
        units = service_state.find(plan, inspector)
        installed = {_canonical(venv) for venv in plan.venvs}
        _check_planned(plan, units, installed, found)
        _check_unlisted(plan, units, installed, inspector, found)
        if units.unreadable_managers:
            found.warnings.append(
                "the running tessera services could not be listed: a service this plan does not "
                "restart would not be noticed"
            )
        if manifest is None and plan.agent_manifest is None:
            manifest, warning = _detected_manifest(units)
            if warning:
                found.warnings.append(warning)
    if manifest is not None:
        reason = _manifest_unwritable(manifest)
        if reason is None and _manifest_venv(plan, inspector) is None:
            reason = "no service virtualenv is known to generate it with; declare a service_venv"
        if reason is not None:
            found.blocking.append(
                f"agent_manifest ({reason}; or set agent_manifest to false and regenerate the "
                "file by hand before the agent host restarts)"
            )
    return found


def _check_packages(plan: Any, found: Findings) -> None:
    if not plan.install_optional_packages:
        return
    try:
        known = deploy_venv_identity.workspace_packages(_workspace(plan))
    except deploy_venv_identity.SourceCopyError:
        found.blocking.append("install_optional_packages (the release's packages are unreadable)")
        return
    unknown = [name for name in plan.install_optional_packages if name not in known]
    if unknown:
        found.blocking.append(
            f"install_optional_packages (not in the release: {', '.join(sorted(unknown))})"
        )


def _check_planned(
    plan: Any, units: service_state.Found, installed: set[str], found: Findings
) -> None:
    errors: dict[str, str | None] = {}
    for name, state in units.planned.items():
        where = f"service.{name}"
        if not state.readable or not state.loaded:
            why = "not a loaded unit" if state.readable else "systemctl cannot show it"
            found.blocking.append(f"{where} ({state.unit.name}: {why})")
            continue
        if state.venv is not None and _canonical(state.venv) in installed:
            continue
        editable = None
        if state.venv is None or not deploy_venv_identity.holds_core(state.venv):
            editable = state.venv and deploy_venv_identity.editable_install(state.venv)
            if not editable:
                found.warnings.append(
                    f"{where}: {state.unit.name} does not run from a virtualenv that holds "
                    "tessera_control, so the code it runs is not checked"
                )
                continue
            if editable.root is None:
                found.warnings.append(
                    f"{where}: {state.unit.name} runs an editable install whose checkout cannot "
                    f"be found ({editable.reason}), so the code it runs is not checked"
                )
                continue
        if state.venv not in errors:
            errors[state.venv] = release_error(plan, state.venv)
        error = errors[state.venv]
        if error is None:
            continue  # the release was installed into it beforehand
        if editable:
            message = (
                f"{state.unit.name} runs an editable install of the checkout {editable.checkout}, "
                f"which is not the release ({error})"
            )
            fix = "Update that checkout to the release, or set service_venv or the service's venv"
        else:
            message = (
                f"{state.unit.name} runs from {state.venv}, which this plan does not install and "
                f"which does not hold the release ({error})"
            )
            fix = "Set service_venv, or the service's venv, to it"
        if plan.allow_undeclared_venvs:
            found.warnings.append(f"{where}: {message}; allowed by allow_undeclared_venvs")
        else:
            found.blocking.append(
                f"{where}.venv ({message}: a restart would run the old code. {fix})"
            )


def _check_unlisted(
    plan: Any,
    units: service_state.Found,
    installed: set[str],
    inspector: Inspector,
    found: Findings,
) -> None:
    times: dict[str, float | None] = {}
    for state in units.unlisted:
        name = state.unit.name
        replaced = state.venv is not None and _canonical(state.venv) in installed
        stale = service_state.process_row(state, inspector, times)["status"] == "stale"
        if not replaced and not stale:
            continue
        why = "this plan replaces the code it runs" if replaced else "it runs older code"
        if name in plan.units_not_restarted and plan.allow_stale_units:
            found.warnings.append(
                f"{name} is not restarted (units_not_restarted) and {why}; allowed by "
                "allow_stale_units"
            )
        elif name in plan.units_not_restarted:
            when = (
                " when no Salad route executes, because a restart can end a paid run"
                if state.salad
                else ""
            )
            found.blocking.append(
                f"units.{name} (running, named in units_not_restarted, and {why}: add it to "
                f"services with its stop_argv and restart_argv{when}, or set allow_stale_units to "
                "true to leave it on the older code and restart it yourself)"
            )
        elif state.salad:
            found.blocking.append(
                f"units.{name} (running, not in the plan, and {why}: add it to services when no "
                "Salad route executes, because a restart can end a paid run, or name it in "
                "units_not_restarted with allow_stale_units and restart it in its own deploy)"
            )
        else:
            found.blocking.append(
                f"units.{name} (running, not in the plan, and {why}: add it to services with "
                "its stop_argv and restart_argv, or name it in units_not_restarted with "
                "allow_stale_units)"
            )


# -- the agent host's manifest ----------------------------------------------------------------


def _detected_manifest(units: service_state.Found) -> tuple[str | None, str | None]:
    for name, state in units.planned.items():
        if not state.hosts_agents:
            continue
        path = state.agent_manifest
        if path is not None and os.path.isabs(path) and "$" not in path:
            return path, None
        return None, (
            f"service.{name} hosts agents but its unit names no manifest file: regenerate it with "
            "the installed release, or set agent_manifest"
        )
    return None, None


def _manifest_unwritable(path: str) -> str | None:
    """Why this run cannot replace the file and leave it as the agent host accepts it."""
    parent = Path(path).parent
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        return "its directory is not writable by this user"
    if not _may_own():
        return (
            "the agent host accepts only a file that root owns, in a directory that root owns, and "
            "this deploy does not run as root"
        )
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        return type(error).__name__
    if not Path(path).is_file() or Path(path).is_symlink():
        return "it is not a regular file"
    return None


def _may_own() -> bool:
    """Whether what this process writes can be left with the owner the agent host trusts."""
    return os.geteuid() in (0, MANIFEST_OWNER)


def manifest_trust_problem(path: str) -> str | None:
    """Why the agent host would refuse the file for its owner, its mode or its directory's."""
    return trust_problem(Path(path), {MANIFEST_OWNER})


def trust_advice(error_class: str) -> str:
    """What to do about ``manifest_<problem>``; empty for another error."""
    if not error_class.startswith("manifest_") or error_class == "manifest_invalid":
        return ""
    return (
        "; the file and its directory must belong to root and be writable by nobody else (chown "
        "root, chmod go-w), then resume"
    )


def _manifest_venv(plan: Any, inspector: Inspector) -> str | None:
    """The venv to generate with: the control plane's, whose registry the host is compared with,
    else the agent host's, else the first the plan installs."""
    units = service_state.managed(plan)
    states = {name: inspector.state(unit) for name, unit in units.items()}
    hosts = [name for name, state in states.items() if state.hosts_agents]
    services = {service.name: service for service in plan.services}
    for name in ("control", *hosts):
        if name not in services:
            continue
        declared = plan.venv_of(services[name])
        detected = states[name].venv if name in states else None
        for venv in (declared, detected):
            if venv is not None and os.access(deploy_services.venv_python(venv), os.X_OK):
                return venv
    return plan.venvs[0] if plan.venvs else None


def agent_manifest_path(plan: Any, inspector: Inspector) -> str | None:
    """The manifest this plan regenerates, or None."""
    if plan.agent_manifest is not None:
        return plan.agent_manifest or None
    if not service_state.managed(plan):
        return None
    return _detected_manifest(service_state.find(plan, inspector))[0]


def refresh_agent_manifest(
    plan: Any, path: str, inspector: Inspector, runner: deploy_services.Runner
) -> dict[str, Any]:
    """Generate the manifest with the installed release and replace ``path`` when it differs.
    Returns the receipt row; ``ok`` false (with ``error_class``) means the agent host must not be
    restarted: the file could not be made, or ``manifest_<problem>`` says why the host would not
    trust it."""
    row: dict[str, Any] = {
        "path": path,
        "ok": False,
        "changed": False,
        "tools": None,
        "sha256": None,
        "previous_sha256": None,
        "error_class": None,
    }
    venv = _manifest_venv(plan, inspector)
    if venv is None:
        return {**row, "error_class": "venv_unknown"}
    try:
        with tempfile.TemporaryDirectory(prefix="tessera-manifest-") as scratch:
            out = Path(scratch) / "manifest.json"
            # -I: neither the working directory nor the environment can supply another release.
            argv = [deploy_services.venv_python(venv), "-I", "-m", "tessera_control.cli"]
            argv += ["mcp", "manifest", "--agent-view", "--out", str(out)]
            code, _output = runner(argv, MANIFEST_TIMEOUT_SECONDS)
            if code != 0:
                return {**row, "error_class": "timeout" if code == 124 else "generate_failed"}
            with open(out, "rb") as handle:
                made = handle.read(MAX_MANIFEST_BYTES + 1)
            tools = json.loads(made)["tools"]
        if len(made) > MAX_MANIFEST_BYTES or not isinstance(tools, list) or not tools:
            return {**row, "error_class": "manifest_invalid"}
        target = Path(path)
        before = target.read_bytes() if target.exists() else None
        row.update(
            tools=len(tools),
            sha256=hashlib.sha256(made).hexdigest(),
            previous_sha256=None if before is None else hashlib.sha256(before).hexdigest(),
        )
        if made != before or manifest_trust_problem(path) is not None:
            if not _may_own():
                # A file this user owns would be refused: the one that is there stays.
                return {**row, "error_class": f"manifest_{manifest_trust_problem(path) or OWNER}"}
            _secure_directory(target.parent)
            _replace(target, made)
            row["changed"] = made != before
        problem = manifest_trust_problem(path)
        if problem is not None:
            return {**row, "error_class": f"manifest_{problem}"}
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {**row, "error_class": type(error).__name__}
    return {**row, "ok": True}


def _secure_directory(directory: Path) -> None:
    """Give the manifest's directory the owner and mode the agent host accepts. A directory that
    many users share (sticky, like ``/tmp``) is left as it is, and then reported."""
    found = directory.stat()
    if found.st_mode & stat.S_ISVTX:
        return
    if found.st_uid != MANIFEST_OWNER:
        os.chown(directory, MANIFEST_OWNER, -1)
    if found.st_mode & OTHERS_WRITE:
        os.chmod(directory, stat.S_IMODE(found.st_mode) & ~OTHERS_WRITE)


def _replace(target: Path, content: bytes) -> None:
    """Replace the file whole, world-readable like the command writes it, with the owner the agent
    host trusts. It keeps its group, which 0644 gives nothing more than others have."""
    from .backup_staging import _fsync_directory

    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fchmod(handle.fileno(), 0o644)
            os.fsync(handle.fileno())
        if os.geteuid() != MANIFEST_OWNER:
            os.chown(temporary, MANIFEST_OWNER, -1)
        if target.exists() and os.geteuid() == 0:
            os.chown(temporary, -1, target.stat().st_gid)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    _fsync_directory(target.parent)


# -- after the restart -------------------------------------------------------------------------


def agent_host_down(
    service: Any, inspector: Inspector, sleep: Callable[[float], None]
) -> str | None:
    """Why the agent host is not up ``SETTLE_SECONDS`` after its health check passed, or None. Its
    health check asks the control plane it reports to, which says nothing about the host itself.
    None for any other service, and for a unit that cannot be read (``verify`` reports that)."""
    unit = service_state.unit_of(service)
    first = None if unit is None else inspector.state(unit)
    if first is None or not first.readable or not first.hosts_agents:
        return None
    waited, state = 0, first
    while True:
        if state.readable and (not state.active or state.pid != first.pid):
            return (
                f"{unit.name} exited after its start; its journal has the reason "
                "(start refused (<code>))"
            )
        if waited >= SETTLE_SECONDS:
            return None
        sleep(SETTLE_POLL_SECONDS)
        waited += SETTLE_POLL_SECONDS
        state = inspector.state(unit)


def _moment(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def verify(
    plan: Any, inspector: Inspector, *, tolerated: frozenset[str]
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """``(rows, failures, warnings)`` for every plan unit and every other running tessera unit."""
    units = service_state.find(plan, inspector)
    times: dict[str, float | None] = {}
    content: dict[str, str | None] = {}
    rows: list[dict[str, Any]] = []
    failures: list[str] = []
    warnings: list[str] = []
    listed = [(name, state) for name, state in units.planned.items()]
    for name, state in [*listed, *((None, state) for state in units.unlisted)]:
        row = {"service": name, **service_state.process_row(state, inspector, times)}
        if name is not None and row["status"] == "current":
            if state.venv not in content:
                content[state.venv] = release_error(plan, state.venv)
            if content[state.venv] is not None and plan.allow_undeclared_venvs:
                warnings.append(
                    f"{name} ({state.unit.name}) does not run the release "
                    f"({content[state.venv]}); allowed by allow_undeclared_venvs"
                )
            elif content[state.venv] is not None:
                row["status"] = "not_the_release"
        row["ok"] = row["status"] == "current"
        text = _problem(name, state, row, content)
        row["reason"] = text
        if name is not None:
            accepted = name in tolerated and row["status"] in {"not_running", "unreadable"}
        else:
            # This run never touched it: only a process proven older than its code fails.
            accepted = row["status"] == "unreadable" or (
                plan.allow_stale_units and state.unit.name in plan.units_not_restarted
            )
        unchecked = row["status"] in {"not_installed", "editable_unresolved"}
        if text is not None:
            (warnings if accepted or unchecked else failures).append(text)
        row["started_at"] = _moment(row["started_at"])
        row["installed_at"] = _moment(row["installed_at"])
        rows.append(row)
    if units.unreadable_managers:
        warnings.append("the running tessera services could not be listed")
    return rows, failures, warnings


def _problem(
    name: str | None, state: Any, row: dict[str, Any], content: dict[str, str | None]
) -> str | None:
    unit = state.unit.name if name is None else f"{name} ({state.unit.name})"
    status = row["status"]
    if status == "current":
        return None
    if status == "stale" and row["editable"]:
        return (
            f"{unit} started {_moment(row['started_at'])}, before the newest source file of the "
            f"checkout {row['checkout']} it runs (editable install) was written "
            f"{_moment(row['installed_at'])}: it runs older code, restart it"
        )
    if status == "stale":
        return (
            f"{unit} started {_moment(row['started_at'])}, before its installed code was written "
            f"{_moment(row['installed_at'])}: it runs older code, restart it"
        )
    if status == "not_the_release" and row["editable"]:
        return (
            f"{unit} runs an editable install of the checkout {row['checkout']}, which is not the "
            f"release: {content[state.venv]}"
        )
    if status == "editable_unresolved":
        editable = deploy_venv_identity.editable_install(state.venv)
        why = "it changed during the check" if editable is None else editable.reason
        return (
            f"{unit} runs an editable install whose checkout cannot be found ({why}): its code is "
            "not checked"
        )
    if status == "not_the_release":
        return f"{unit} runs from a virtualenv that does not hold the release: " + str(
            content[state.venv]
        )
    if status == "not_installed":
        return f"{unit} runs no installed tessera_control: its code is not checked"
    if status == "not_running":
        return f"{unit} is not running" if name is not None else None
    return f"{unit}: its process or its virtualenv could not be read"


__all__ = [
    "Findings",
    "agent_host_down",
    "agent_manifest_path",
    "manifest_trust_problem",
    "packages_root",
    "preflight",
    "refresh_agent_manifest",
    "release_error",
    "release_source",
    "trust_advice",
    "verify",
]

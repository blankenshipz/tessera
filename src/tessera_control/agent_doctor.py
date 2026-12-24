"""``tessera agent doctor``: read-only health and onboarding checks for hosted agents.

Also runs as ``python -m tessera_control.agent_doctor``. It answers "why is my platform agent not
working?" in one call, in this order:

* ``runtime.*``: the Python version, the hosted agent's modules and API-key variables (by name);
* ``state.dir``, ``agents.files``, ``agents.manifest``: the local files, under the host's own rules;
* ``control.*``: the control URL and the two public health routes, asked without a credential;
* ``owner.*``: the owner header file, and that control accepts it as an owner credential;
* ``hosted.*``: what the project's hosted agents last reported.

It writes nothing and sends only GET requests, to a loopback address. The owner header goes only to
a service that first answered the liveness route, which does not authenticate that service. Neither
a token, a value from a file or environment variable, nor a response body is printed;
agent-reported names are sanitized.

A check that was not asked for is a WARN, never a PASS. Exit code 0: nothing failed (warnings are
allowed); 1: at least one check failed; 2: wrong usage.
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import re
import shlex
import stat
import sys
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .agent_talk_render import (
    STALE_SECONDS,
    _age_seconds,
    _duration,
    error_hint,
    next_step,
    sanitize_terminal_text,
)

DEFAULT_CONTROL_URL = "http://127.0.0.1:8765"
DEFAULT_TIMEOUT_SECONDS = 5.0
MAX_TIMEOUT_SECONDS = 300.0
MAX_BODY_BYTES = 1024 * 1024  # as LocalTransport
MIN_PYTHON = (3, 11)  # requires-python in pyproject.toml
MANIFEST_NAME = "platform-agent-manifest.json"
RUNTIME_MODULES = (
    "tessera_agent.agent_loop",
    "tessera_agent.agent_policy",
    "tessera_agent.agent_supervisor",
    "tessera_agent.service_startup",
    "tessera_control.tool_registry",
)
SCOPE_NOTE = (
    "Read-only checks made as this user, from this shell. They do NOT verify the hosted service's "
    "own credential or environment, the tool catalog digest or a model, and do not show that an "
    "agent does useful work."
)
PASS, WARN, FAIL = "pass", "warn", "fail"

_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")
_OFFLINE_HINT = "run again without --offline"

# (path, authorization or None) -> (HTTP status, JSON body or None); raises ReviewError.
Transport = Callable[[str, str | None], tuple[int, Any]]


class Report:
    """The checks made so far. All text is reduced to one safe line on the way in."""

    def __init__(self) -> None:
        self.checks: list[dict[str, str]] = []

    def add(self, check_id: str, status: str, message: str, hint: str | None = None) -> None:
        found = {"id": check_id, "status": status, "message": sanitize_terminal_text(message)}
        if hint:
            found["hint"] = sanitize_terminal_text(hint)
        self.checks.append(found)

    def as_dict(self) -> dict[str, Any]:
        summary = {
            status: sum(check["status"] == status for check in self.checks)
            for status in (PASS, WARN, FAIL)
        }
        return {
            "ok": not summary[FAIL],
            "summary": summary,
            "checks": self.checks,
            "scope_note": SCOPE_NOTE,
        }


# -- this computer ----------------------------------------------------------------------------
def check_runtime(
    report: Report,
    environment: Mapping[str, str],
    *,
    version: tuple[int, ...] | None = None,
    modules: tuple[str, ...] = RUNTIME_MODULES,
) -> None:
    version = tuple(sys.version_info[:3]) if version is None else version
    found = ".".join(str(part) for part in version)
    needed = ".".join(str(part) for part in MIN_PYTHON)
    if version[:2] >= MIN_PYTHON:
        report.add("runtime.python", PASS, f"Python {found} is supported")
    else:
        report.add(
            "runtime.python",
            FAIL,
            f"Python {found} is too old",
            f"install Tessera with Python {needed} or newer",
        )
    broken = []
    missing = set()
    for name in modules:
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as error:  # its name is a module's, not a value
            absent = error.name or "unknown"
            missing.add(absent.partition(".")[0])
            broken.append(f"{name} (ModuleNotFoundError: no module named {absent})")
        except Exception as error:  # noqa: BLE001 - a broken install can raise anything
            broken.append(f"{name} ({type(error).__name__})")
    if broken:
        report.add(
            "runtime.packages",
            FAIL,
            f"cannot import: {', '.join(broken)}",
            _packages_hint(missing),
        )
    else:
        report.add("runtime.packages", PASS, "the hosted agent's modules can be imported")
    _check_environment(report, environment)


def _packages_hint(missing: set[str]) -> str:
    if "mcp" in missing:
        return (
            "install Tessera with its mcp extra in this Python environment: "
            "pip install 'PATH_TO_TESSERA[mcp]', or uv sync --locked --extra mcp in a checkout"
        )
    others = sorted(name for name in missing if not name.startswith("tessera_"))
    if others:
        return f"install the missing dependency in this Python environment: {', '.join(others)}"
    return "reinstall Tessera and its dependencies in this Python environment"


def _check_environment(report: Report, environment: Mapping[str, str]) -> None:
    from tessera_agent.model_destinations import FORBIDDEN_ENVIRONMENT

    present = [name for name in FORBIDDEN_ENVIRONMENT if name in environment]
    if present:
        report.add(
            "runtime.environment",
            WARN,  # this shell's environment, which need not be the service's
            f"API-key variable set in this environment: {', '.join(present)}; "
            "a hosted-agent service started with it refuses to start",
            f"unset {' '.join(present)}, and make sure the service's own environment lacks it",
        )
    else:
        report.add("runtime.environment", PASS, "no API-key variable is set in this environment")


def check_state_dir(report: Report, state_dir: Path | None) -> None:
    check_id = "state.dir"
    if state_dir is None:
        report.add(check_id, WARN, "not checked", "pass --state-dir DIR (the host's own)")
        return
    try:
        info = os.stat(state_dir)
    except FileNotFoundError:
        report.add(
            check_id,
            FAIL,
            "the state directory does not exist",
            "check --state-dir, or create the directory for the service's user",
        )
        return
    except OSError:
        report.add(
            check_id,
            FAIL,
            "the state directory cannot be read by this user",
            "run the doctor as the service's user",
        )
        return
    except ValueError:  # a NUL byte
        report.add(check_id, FAIL, "the state directory is not a valid path", "check --state-dir")
        return
    if not stat.S_ISDIR(info.st_mode):
        report.add(check_id, FAIL, "the state path is not a directory", "check --state-dir")
    elif not os.access(state_dir, os.R_OK | os.W_OK | os.X_OK):
        report.add(
            check_id,
            FAIL,
            "the state directory is not writable by this user",
            "run the doctor as the service's user; if it still fails, correct the owner or mode",
        )
    else:
        report.add(check_id, PASS, "the state directory exists and this user may write to it")


# -- the operator's files ---------------------------------------------------------------------
def _file_hint(problem: Mapping[str, str]) -> str:
    if problem.get("hint"):
        return problem["hint"]
    code = problem["code"]
    if code.endswith("unreadable"):
        return "run the doctor as a user who may read it (root on the host)"
    if code == "missing":
        return "check the path"
    return "correct the file, then run the doctor again (see docs/hosted-agents.md, Files)"


def check_agent_files(report: Report, agents_dir: Path | None, trusted_uid: int | None) -> None:
    check_id = "agents.files"
    if agents_dir is None:
        report.add(
            check_id,
            WARN,
            "not checked",
            "pass --agents-dir DIR, and --trusted-uid UID for a copy that root does not own",
        )
        return
    from tessera_agent.agent_preflight import check_agents_dir

    found = check_agents_dir(agents_dir, trusted_uid=trusted_uid)
    problems = [*found["problems"], *(p for a in found["agents"] for p in a["problems"])]
    for problem in problems:
        report.add(
            check_id,
            FAIL,
            f"{problem['file']}: {problem['message']} [{problem['code']}]",
            _file_hint(problem),
        )
    if not problems:
        report.add(check_id, PASS, f"{len(found['agents'])} agent profile and policy pair(s) load")


def check_manifest(
    report: Report, agents_dir: Path | None, manifest: Path | None, trusted_uid: int | None
) -> None:
    check_id = "agents.manifest"
    if manifest is None and agents_dir is None:
        report.add(check_id, WARN, "not checked", "pass --agents-dir DIR or --manifest FILE")
        return
    from tessera_agent.agent_preflight import _unsafe
    from tessera_agent.agent_supervisor import (
        ProfileError,
        read_platform_manifest,
        registry_from_manifest,
    )

    path = manifest if manifest is not None else agents_dir / MANIFEST_NAME
    trusted = 0 if trusted_uid is None else trusted_uid
    regenerate = (
        "regenerate it with the installed release: tessera mcp manifest --agent-view --out FILE"
    )
    unsafe = _unsafe(path, path.name, trusted)
    if unsafe is not None:
        hint = regenerate if unsafe["code"] == "missing" else _file_hint(unsafe)
        report.add(check_id, FAIL, f"the platform manifest {unsafe['message']}", hint)
        return
    try:
        document = read_platform_manifest(path, trusted_uids=(trusted,))
    except ProfileError as error:  # a fixed text
        # The file itself passed _unsafe, so an ownership refusal is about its directory.
        directory = "must be owned by a trusted operator" in str(error)
        report.add(
            check_id,
            FAIL,
            f"{error} (its directory is not)" if directory else str(error),
            f"correct the directory's owner (uid {trusted}) and mode: chmod go-w"
            if directory
            else regenerate,
        )
        return
    except RecursionError:
        report.add(check_id, FAIL, "the platform manifest is nested too deeply", regenerate)
        return
    if not isinstance(document, dict):
        report.add(check_id, FAIL, "the platform manifest is not a JSON object", regenerate)
        return
    tools = document.get("tools")
    if not isinstance(tools, list) or not tools:
        report.add(check_id, FAIL, "the platform manifest lists no tools", regenerate)
        return
    try:
        registry_from_manifest(document)  # as the host does at start
    except ImportError:  # the installation's fault, not the manifest's
        raise
    except Exception as error:  # noqa: BLE001 - its text can quote the file
        report.add(
            check_id,
            FAIL,
            f"the host cannot load the platform manifest ({type(error).__name__})",
            regenerate,
        )
        return
    report.add(
        check_id,
        PASS,
        f"the host can load the platform manifest, which lists {len(tools)} tool(s); "
        "its digest was not compared with control",
    )


# -- the control plane ------------------------------------------------------------------------
def http_transport(origin: str, timeout: float) -> Transport:
    """GET only, no proxy, no redirect; the credential is sent only when the caller passes it.

    ``timeout`` is a deadline for the whole request. A socket timeout alone restarts with every
    byte, in the headers as well as the body, so the request runs in a thread that is waited for
    only that long; a daemon thread, so an abandoned one cannot keep the command running.
    """
    import urllib.error
    import urllib.request

    from .agent_research_review import LocalTransport, transport_error

    opener = LocalTransport(origin, "").opener

    def fetch(request: urllib.request.Request) -> tuple[int, Any]:
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read(MAX_BODY_BYTES + 1)
                if len(raw) > MAX_BODY_BYTES:
                    raise ValueError("the body is too large")
                return response.status, json.loads(raw)
        except urllib.error.HTTPError as error:
            with error:
                raw = error.read(65536)
            try:
                return error.code, json.loads(raw)
            except ValueError:
                return error.code, None

    def get(path: str, authorization: str | None) -> tuple[int, Any]:
        headers = {"Authorization": authorization} if authorization else {}
        request = urllib.request.Request(origin + path, headers=headers, method="GET")
        outcome: list[tuple[int, Any] | Exception] = []

        def work() -> None:
            try:
                outcome.append(fetch(request))
            except Exception as error:  # noqa: BLE001 - raised again below, by the caller
                outcome.append(error)

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        worker.join(timeout)
        found = outcome[0] if outcome else TimeoutError()
        if isinstance(found, Exception):
            raise transport_error(found, timeout=timeout, mutating=False) from None
        return found

    return get


def _health(transport: Transport, path: str) -> tuple[int | None, Mapping, str, str]:
    """(status, body, what went wrong, hint) of one public health route."""
    from .agent_research_review import ReviewError

    try:
        status, body = transport(path, None)
    except ReviewError as error:
        return None, {}, str(error), error_hint(None, None, exc=error)
    body = body if isinstance(body, Mapping) else {}
    return status, body, f"unexpected answer (HTTP {status})", error_hint(None, None)


def check_control(report: Report, transport: Transport) -> bool:
    """Both health routes. True when the liveness route answered, ready or not."""
    status, body, message, hint = _health(transport, "/health/live")
    if status != 200 or body.get("status") != "live":
        report.add("control.live", FAIL, message, hint)
        report.add(
            "control.ready", WARN, "not checked: control is not live", "correct control.live first"
        )
        return False
    report.add("control.live", PASS, "the control plane is running")

    status, body, message, hint = _health(transport, "/health/ready")
    if status == 200 and body.get("status") == "ready":
        report.add("control.ready", PASS, "the control plane is ready")
    elif status == 503:
        reason = body.get("reason")
        known = isinstance(reason, str) and _REASON.fullmatch(reason)
        report.add(
            "control.ready",
            FAIL,
            "the control plane is running but not ready" + (f" ({reason})" if known else ""),
            "wait a moment if it has just started; otherwise check the control plane's own log",
        )
    else:
        report.add("control.ready", FAIL, message, hint)
    return True


def read_header(report: Report, owner_header: str | None) -> str | None:
    check_id = "owner.header"
    if not owner_header:
        report.add(
            check_id, WARN, "not checked", "pass --owner-header FILE and --project-id PROJECT_ID"
        )
        return None
    from .agent_research_review import ReviewError, read_owner_header

    hint = "use a file you own, mode 0600, not a link, with one line: Authorization: Bearer TOKEN"
    try:
        value = read_owner_header(owner_header)
    except ReviewError as error:  # a fixed text
        report.add(check_id, FAIL, str(error), hint)
        return None
    except ValueError:  # a NUL byte
        report.add(
            check_id, FAIL, "the owner header file is not a valid path", "check --owner-header"
        )
        return None
    if not (value.isascii() and value.isprintable()):
        report.add(check_id, FAIL, "Owner header file is malformed", hint)
        return None
    report.add(check_id, PASS, "the owner header file is private and well formed")
    return value


def check_owner(
    report: Report, transport: Transport, authorization: str, project_id: str
) -> list[Mapping] | None:
    """The project's agents, once control has accepted the credential as an owner's."""
    from urllib.parse import quote

    from .agent_research_review import ReviewError

    check_id = "owner.access"
    try:
        status, body = transport(f"/projects/{quote(project_id, safe='')}/agents", authorization)
    except ReviewError as error:
        report.add(check_id, FAIL, str(error), error_hint(None, None, exc=error))
        return None
    if status == 200:
        agents = body.get("agents") if isinstance(body, Mapping) else None
        if isinstance(agents, list) and all(isinstance(item, Mapping) for item in agents):
            report.add(check_id, PASS, "control accepts the credential as an owner of the project")
            return agents
        report.add(check_id, FAIL, "unexpected answer (HTTP 200)", error_hint(None, None))
        return None
    message = {
        401: "control does not accept the credential (HTTP 401)",
        403: "the credential may not read this project's agents (HTTP 403)",
        404: "control does not find this project for the credential (HTTP 404)",
    }.get(status, f"the agents could not be listed (HTTP {status})")
    hint = "verify --project-id" if status == 404 else error_hint(status, body)
    report.add(check_id, FAIL, message, hint)
    return None


def check_hosted(report: Report, agents: list[Mapping], *, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    if not agents:
        report.add(
            "hosted.agents",
            WARN,
            "no agent has reported in this project or been addressed",
            "check --project-id and that the hosted-agent service is running",
        )
        return
    healthy = 0
    for found in agents:
        age = _age_seconds(found.get("reported_at"), now)
        concerns = []
        if not found.get("reported_at"):
            concerns.append("never reported")
        elif age is None:
            concerns.append("its report time is unreadable")
        elif age > STALE_SECONDS:
            concerns.append(f"STALE, last report {_duration(age)} ago")
        if found.get("killed"):
            concerns.append("killed (the project's kill switch is on)")
        if found.get("paused"):
            concerns.append("paused")
        if found.get("state") == "control_unreachable":
            concerns.append("its host could not reach control")
        if not concerns:
            healthy += 1
            continue
        name = sanitize_terminal_text(str(found.get("agent")))
        hint = f"tessera agent status {shlex.quote(name)}"
        step = next_step(found, age)
        report.add(
            "hosted.agent",
            WARN,
            f"{name}: {'; '.join(concerns)}",
            f"{hint}; {step}" if step else hint,
        )
    report.add(
        "hosted.agents",
        PASS if healthy else WARN,
        f"{len(agents)} agent(s) listed; {healthy} reported within {STALE_SECONDS} s "
        "and not paused or killed",
        None if healthy else "no agent is working; see the hosted.agent warnings",
    )


def _check_network(
    report: Report,
    arguments: argparse.Namespace,
    make_transport: Callable[[str, float], Transport],
    now: datetime | None,
) -> None:
    from .agent_research_review import ReviewError, control_origin

    origin = None
    try:
        origin = control_origin(arguments.control_url)
    except (ReviewError, ValueError):
        report.add(
            "control.url",
            FAIL,
            "the control URL is not a loopback http://HOST:PORT address",
            f"correct --control-url (default {DEFAULT_CONTROL_URL})",
        )
    else:
        report.add("control.url", PASS, "the control URL is a loopback address")

    transport = None
    live = False
    if arguments.offline:
        for check_id in ("control.live", "control.ready"):
            report.add(check_id, WARN, "skipped: --offline", _OFFLINE_HINT)
    elif origin is not None:
        transport = make_transport(origin, arguments.timeout)
        live = check_control(report, transport)
    else:
        for check_id in ("control.live", "control.ready"):
            report.add(
                check_id, WARN, "not checked: no valid control URL", "correct control.url first"
            )

    authorization = read_header(report, arguments.owner_header)
    if arguments.offline:
        blocked = "skipped: --offline", _OFFLINE_HINT
    elif not arguments.owner_header or not arguments.project_id:
        blocked = "not checked", "pass both --owner-header FILE and --project-id PROJECT_ID"
    elif authorization is None:
        blocked = "not checked: no usable owner header", "correct owner.header first"
    elif transport is None or not live:
        blocked = "not checked: control was not reached", "correct the control checks first"
    else:
        agents = check_owner(report, transport, authorization, arguments.project_id)
        if agents is not None:
            check_hosted(report, agents, now=now)
            return
        report.add(
            "hosted.agents", WARN, "not checked: no owner access", "correct owner.access first"
        )
        return
    for check_id in ("owner.access", "hosted.agents"):
        report.add(check_id, WARN, *blocked)


# -- the command ------------------------------------------------------------------------------
def _timeout(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and 0 < value <= MAX_TIMEOUT_SECONDS):
        raise argparse.ArgumentTypeError(
            f"must be a number of seconds above 0 and at most {MAX_TIMEOUT_SECONDS:g}"
        )
    return value


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--control-url", default=DEFAULT_CONTROL_URL)
    parser.add_argument("--owner-header", metavar="FILE", help="also check the owner credential")
    parser.add_argument("--project-id", help="the project whose hosted agents to check")
    parser.add_argument(
        "--agents-dir", type=Path, metavar="DIR", help="also check the agents' files"
    )
    parser.add_argument(
        "--manifest", type=Path, metavar="FILE", help=f"default: {MANIFEST_NAME} in --agents-dir"
    )
    parser.add_argument(
        "--trusted-uid",
        type=int,
        help="the uid that may own the files (default: root, as the host)",
    )
    parser.add_argument(
        "--state-dir", type=Path, metavar="DIR", help="also check the host's state directory"
    )
    parser.add_argument(
        "--timeout",
        type=_timeout,
        default=DEFAULT_TIMEOUT_SECONDS,
        metavar="SECONDS",
        help=f"deadline for each request (default {DEFAULT_TIMEOUT_SECONDS:g})",
    )
    parser.add_argument("--offline", action="store_true", help="skip every network check")
    parser.add_argument("--json", action="store_true", help="print one JSON object")


def _guarded(report: Report, check_id: str, check: Callable[[], None]) -> None:
    """One broken check must not hide the others; only the exception's class is named."""
    try:
        check()
    except Exception as error:  # noqa: BLE001
        report.add(
            check_id,
            FAIL,
            f"the check itself failed ({type(error).__name__})",
            "check that this Tessera installation is complete",
        )


def diagnose(
    arguments: argparse.Namespace,
    *,
    environment: Mapping[str, str] | None = None,
    make_transport: Callable[[str, float], Transport] = http_transport,
    now: datetime | None = None,
    modules: tuple[str, ...] = RUNTIME_MODULES,
) -> dict[str, Any]:
    report = Report()
    environment = os.environ if environment is None else environment
    directory, trusted = arguments.agents_dir, arguments.trusted_uid
    _guarded(report, "runtime", lambda: check_runtime(report, environment, modules=modules))
    _guarded(report, "state.dir", lambda: check_state_dir(report, arguments.state_dir))
    _guarded(report, "agents.files", lambda: check_agent_files(report, directory, trusted))
    _guarded(
        report,
        "agents.manifest",
        lambda: check_manifest(report, directory, arguments.manifest, trusted),
    )
    _guarded(report, "control", lambda: _check_network(report, arguments, make_transport, now))
    return report.as_dict()


def render_text(result: Mapping[str, Any]) -> str:
    lines = []
    for check in result["checks"]:
        lines.append(f"{check['status'].upper()}  {check['id']}  {check['message']}")
        if check["status"] != PASS and check.get("hint"):
            lines.append(f"      hint: {check['hint']}")
    counts = result["summary"]
    verdict = "no check failed" if result["ok"] else "problems found"
    lines.append(
        f"Result: {verdict} ({counts[PASS]} passed, {counts[WARN]} warnings, {counts[FAIL]} failed)"
    )
    lines.append(f"Note: {result['scope_note']}")
    return "\n".join(lines)


def run(arguments: argparse.Namespace, out: Callable[[str], None] = print, **options: Any) -> int:
    """Run the checks and print them; ``options`` are ``diagnose``'s test seams."""
    result = diagnose(arguments, **options)
    out(json.dumps(result, sort_keys=True) if arguments.json else render_text(result))
    return 0 if result["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tessera agent doctor",
        description="Read-only health and onboarding checks for hosted agents.",
    )
    add_arguments(parser)
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())

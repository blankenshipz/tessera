"""``tessera api check`` and ``tessera mcp check``: read-only smoke checks.

Exit status: 0 when no check failed, 1 when one did, 2 for a usage error.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx

    from .live_check import Report
    from .live_check_mcp import LiveServer

DEFAULT_URL = "http://127.0.0.1:8765"
MAX_SECONDS = 120.0
MIN_BYTES, MAX_BYTES = 1024, 64 * 1024 * 1024
# Why the MCP server was not started.
_API_FAILED = "the API checks failed, so the credential was not used"
_TOKEN_UNUSABLE = "the credential file is not usable"


def _seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not 0 < value <= MAX_SECONDS:  # false for NaN as well
        raise argparse.ArgumentTypeError(f"must be over 0 and at most {MAX_SECONDS:g} seconds")
    return value


def _bytes(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        value = 0
    if not MIN_BYTES <= value <= MAX_BYTES:
        raise argparse.ArgumentTypeError(f"must be from {MIN_BYTES} to {MAX_BYTES}")
    return value


def _command(text: str) -> list[str]:
    try:
        words = shlex.split(text)
    except ValueError:
        words = []
    if not words:
        raise argparse.ArgumentTypeError("must be a program and its arguments, shell-quoted")
    return words


def _add_options(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--control-url",
        help=f"control API origin (default: TESSERA_CONTROL_URL, else {DEFAULT_URL})",
    )
    command.add_argument(
        "--token-file",
        type=Path,
        help="owner-only file holding a credential; never the credential itself "
        "(default: TESSERA_AGENT_TOKEN_FILE)",
    )
    command.add_argument(
        "--destination",
        help="destination the agent credential is bound to (default: TESSERA_AGENT_DESTINATION)",
    )
    command.add_argument(
        "--ca-file", type=Path, help="PEM CA bundle for HTTPS (default: TESSERA_CONTROL_CA_FILE)"
    )
    command.add_argument(
        "--max-bytes",
        type=_bytes,
        default=4 * 1024 * 1024,
        help="largest reply, or MCP server output, to read (default: %(default)s)",
    )
    command.add_argument("--json", action="store_true", help="print one JSON object")
    mcp = command.add_argument_group("MCP server")
    mcp.add_argument("--project-id", help="project of the credential (default: TESSERA_PROJECT_ID)")
    mcp.add_argument(
        "--manifest",
        type=Path,
        help="tool manifest (default: the one in this source checkout, else one built from "
        "this installation)",
    )
    mcp.add_argument(
        "--server-command",
        type=_command,
        help="command that starts the stdio MCP server, run without a shell "
        "(default: this Python's tessera_mcp.server)",
    )


def _add_mcp_timeout(command: argparse.ArgumentParser, *names: str) -> None:
    command.add_argument(
        *names,
        dest="mcp_timeout",
        type=_seconds,
        default=20.0,
        help="seconds for the whole MCP handshake, server start included; ending the server can "
        "take a few more (default: %(default)s)",
    )


def add_api_parser(subcommands: argparse._SubParsersAction) -> None:
    command = subcommands.add_parser("api", help="control API checks (read-only)")
    actions = command.add_subparsers(dest="api_action", required=True)
    check = actions.add_parser(
        "check", help="smoke-check a running control API; sends only GET requests"
    )
    _add_options(check)
    check.add_argument(
        "--timeout",
        type=_seconds,
        default=5.0,
        help="seconds for each request, connect and body included (default: %(default)s)",
    )
    _add_mcp_timeout(check, "--mcp-timeout")
    check.add_argument("--mcp", action="store_true", help="also run the tessera mcp check checks")
    check.add_argument(
        "--offline",
        action="store_true",
        help="no network: check only the schema (and, with --mcp, the tool registry)",
    )


def add_mcp_action(actions: argparse._SubParsersAction) -> None:
    check = actions.add_parser(
        "check",
        help="compare the MCP server's tools with the manifest and try a handshake; calls no tool",
    )
    _add_options(check)
    _add_mcp_timeout(check, "--timeout", "--mcp-timeout")
    check.add_argument(
        "--offline", action="store_true", help="do not start the server; check the registry only"
    )


def _apply_environment(arguments: argparse.Namespace) -> None:
    """Fill options left out from the MCP server's own configuration references."""
    for option, name, kind in (
        ("control_url", "TESSERA_CONTROL_URL", str),
        ("token_file", "TESSERA_AGENT_TOKEN_FILE", Path),
        ("destination", "TESSERA_AGENT_DESTINATION", str),
        ("ca_file", "TESSERA_CONTROL_CA_FILE", Path),
        ("project_id", "TESSERA_PROJECT_ID", str),
    ):
        if getattr(arguments, option) is None and os.environ.get(name):
            setattr(arguments, option, kind(os.environ[name]))
    arguments.control_url = arguments.control_url or DEFAULT_URL
    for option in ("token_file", "ca_file"):
        if getattr(arguments, option) is not None:
            setattr(arguments, option, getattr(arguments, option).expanduser())


def _read_token(report: Report, arguments: argparse.Namespace, origin: str) -> str | None:
    """The credential, by the MCP server's own file rules; an unusable file is reported."""
    from tessera_mcp.config import Config

    try:
        token = Config(origin, arguments.token_file, "unused", "unused").token()
        if any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError("Invalid agent credential reference")
    except ValueError as error:  # fixed texts; none holds the path or the content
        report.fail(
            "auth.credential",
            str(error),
            "Use a regular file you own with mode 0600 that holds only the token (no symlink).",
        )
        return None
    report.secrets.append(token)
    return token


def _live_server(
    arguments: argparse.Namespace, origin: str | None
) -> tuple[LiveServer | None, str]:
    """The server to start, or None and the reason."""
    from .live_check_mcp import LiveServer

    if arguments.offline:
        return None, "--offline was given"
    if origin is None:
        return None, "the control URL is not usable"
    references = {
        "TESSERA_AGENT_TOKEN_FILE": arguments.token_file,
        "TESSERA_PROJECT_ID": arguments.project_id,
        "TESSERA_AGENT_DESTINATION": arguments.destination,
    }
    missing = [name for name, value in references.items() if value is None]
    # A command given explicitly may bring its own configuration.
    if missing and arguments.server_command is None:
        return None, f"no value for {', '.join(missing)}"
    environment = {**os.environ, "TESSERA_CONTROL_URL": origin}
    environment.update({name: str(value) for name, value in references.items() if value})
    if arguments.ca_file is not None:
        environment["TESSERA_CONTROL_CA_FILE"] = str(arguments.ca_file)
    command = arguments.server_command or [sys.executable, "-m", "tessera_mcp.server"]
    return LiveServer(command, environment, arguments.mcp_timeout, arguments.max_bytes), ""


def _api_checks(
    report: Report,
    arguments: argparse.Namespace,
    origin: str,
    transport: httpx.BaseTransport | None,
) -> str:
    """Returns why the MCP server may not be given the credential (empty when it may)."""
    from .live_check import Probe
    from .live_check_api import check_api

    try:
        probe = Probe(
            origin,
            timeout=arguments.timeout,
            max_bytes=arguments.max_bytes,
            ca_file=arguments.ca_file,
            transport=transport,
        )
    except OSError:
        report.fail(
            "api.ca_file",
            "the CA file is missing, unreadable or not PEM; nothing was sent",
            "Give --ca-file a readable PEM bundle.",
        )
        return _API_FAILED
    token, reason = None, "no credential file was given"
    if arguments.token_file is not None:
        token, reason = _read_token(report, arguments, origin), ""
    trusted = check_api(
        report, probe, token=token, destination=arguments.destination, no_token=reason
    )
    if arguments.token_file is not None and token is None:
        return _TOKEN_UNUSABLE
    return "" if trusted else _API_FAILED


def run_check(
    arguments: argparse.Namespace,
    *,
    api: bool,
    mcp: bool,
    transport: httpx.BaseTransport | None = None,
    popen: Callable[..., Any] = subprocess.Popen,
) -> Report:
    """Run the chosen checks. ``transport`` and ``popen`` replace the network and the child."""
    from .live_check import Report
    from .live_check_api import check_generated_openapi, check_url

    _apply_environment(arguments)
    report = Report()
    origin, withheld = None, ""
    if not arguments.offline:
        origin = check_url(report, arguments.control_url)
    if api:
        if arguments.offline or origin is None:
            why = "--offline was given" if arguments.offline else "the control URL is not usable"
            report.warn(
                "api.live",
                f"not checked, nor any other request: {why}",
                "Run without --offline and with a valid --control-url to check a server.",
            )
            check_generated_openapi(report, why)
        else:
            withheld = _api_checks(report, arguments, origin, transport)
    if mcp:
        from .live_check_mcp import check_mcp

        server, reason = _live_server(arguments, origin)
        if server is not None and arguments.token_file is not None and not api:
            if _read_token(report, arguments, origin) is None:
                withheld = _TOKEN_UNUSABLE
        if server is not None and withheld:
            server, reason = None, withheld
        check_mcp(report, manifest=arguments.manifest, server=server, not_live=reason, popen=popen)
    return report


def run(arguments: argparse.Namespace) -> int:
    api = arguments.command == "api"
    report = run_check(arguments, api=api, mcp=not api or arguments.mcp)
    print(json.dumps(report.as_dict(), indent=2) if arguments.json else report.render())
    return 0 if report.ok else 1

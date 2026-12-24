"""Read-only setup check and error explainer for the Tessera MCP server.

``python -m tessera_mcp.doctor`` runs the server's own configuration and credential checks and
names the one that fails. It is offline unless ``--probe`` is given. Output is limited to
variable names, granted scope names and the fixed text below: never an environment value, the
token, the endpoint, a file path or the text of an unrecognised exception.
"""

import argparse
import json
import os
import re
import ssl
import stat
from dataclasses import asdict, dataclass
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import urlsplit

from tessera_mcp.config import Config

SCHEMA = "tessera.mcp.doctor.v1"
REQUIRED_ENV = (
    "TESSERA_CONTROL_URL",
    "TESSERA_AGENT_TOKEN_FILE",
    "TESSERA_PROJECT_ID",
    "TESSERA_AGENT_DESTINATION",
)
OPTIONAL_ENV = ("TESSERA_CONTROL_CA_FILE",)
PROBE_DEADLINE_SECONDS = 8.0  # the server's own bound on its startup scope read
SCOPE_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


@dataclass(frozen=True)
class Entry:
    """One fixed adapter text. ``code`` is a stable lookup key; the server does not emit it."""

    code: str
    source: str  # "config" | "client" | "server" | "doctor"
    match: str  # exact message (config) or literal fragment (client/server); "" for doctor
    meaning: str
    hint: str


# Order is match order for ``explain``: MCP-TOOL-003 must precede MCP-TOOL-004.
CATALOG: tuple[Entry, ...] = (
    Entry(
        "MCP-CFG-001",
        "config",
        "Missing Tessera MCP configuration reference",
        "A required environment variable is not set.",
        f"Set every one of {', '.join(REQUIRED_ENV)} in the MCP host's server entry.",
    ),
    Entry(
        "MCP-CFG-002",
        "config",
        "Control endpoint must be an http(s) origin without credentials",
        "The control endpoint is not a plain http(s) origin.",
        "Set TESSERA_CONTROL_URL to scheme://host[:port] only: no path, query, fragment or "
        "user:password.",
    ),
    Entry(
        "MCP-CFG-003",
        "config",
        "Remote control endpoints require verified HTTPS",
        "The control endpoint uses plain http for a host that is not loopback.",
        "Use https, with TESSERA_CONTROL_CA_FILE for a private CA; plain http is accepted only "
        "for localhost, 127.0.0.1 and IPv6 loopback, written http://[::1][:port].",
    ),
    Entry(
        "MCP-CFG-004",
        "config",
        "Project and enrolled destination are required",
        "The project or destination is empty, or the destination is too long.",
        "Set TESSERA_PROJECT_ID and TESSERA_AGENT_DESTINATION to non-empty values, the "
        "destination exactly as enrolled and at most 256 characters.",
    ),
    Entry(
        "MCP-CFG-005",
        "config",
        "Invalid destination",
        "The destination contains a line break.",
        "Remove the line break from TESSERA_AGENT_DESTINATION.",
    ),
    Entry(
        "MCP-CFG-006",
        "doctor",
        "",
        "The configured CA bundle cannot be loaded.",
        "Point TESSERA_CONTROL_CA_FILE at a readable PEM CA bundle, or unset it to use system "
        "trust.",
    ),
    Entry(
        "MCP-CFG-007",
        "doctor",
        "",
        "The MCP SDK is not installed, so the server cannot start.",
        "Install Tessera with its mcp extra in the Python environment that runs the server.",
    ),
    Entry(
        "MCP-CRED-001",
        "config",
        "Agent credential reference must be an owner-only regular file",
        "The credential file is not a private regular file, or it is too large.",
        "Set TESSERA_AGENT_TOKEN_FILE to a regular file, not to a directory or an empty value. "
        "The file must be owned by the user running the server, with no group or other access "
        "(chmod 600) and at most 8192 bytes; never loosen its permissions. A service manager's "
        "root-owned 0400 or 0440 file directly in $CREDENTIALS_DIRECTORY is also accepted.",
    ),
    Entry(
        "MCP-CRED-002",
        "config",
        "Agent credential reference is unavailable",
        "The credential file cannot be opened.",
        "Point TESSERA_AGENT_TOKEN_FILE at an existing file the server's user can read, not at a "
        "symbolic link.",
    ),
    Entry(
        "MCP-CRED-003",
        "config",
        "Invalid agent credential reference",
        "The credential file does not hold exactly one token.",
        "Re-enroll rather than editing the file: it is empty, is not text, or holds whitespace "
        "inside the token.",
    ),
    Entry(
        "MCP-NET-001",
        "client",
        "Control API unavailable or invalid response",
        "Control was unreachable, timed out, failed TLS verification or gave an unusable answer.",
        "Check that the control service is running and that TESSERA_CONTROL_URL and any "
        "TESSERA_CONTROL_CA_FILE are right; the request is not retried automatically.",
    ),
    Entry(
        "MCP-NET-002",
        "client",
        "Control API denied or rejected request (HTTP",
        "Control answered with an error status; its body is never relayed.",
        "401 or 403 usually means the credential expired, was revoked, or does not match the "
        "enrolled destination or project, so renew or re-enroll (docs/installation.md, "
        '"Credential expiry, interruption and recovery"); 404 means the record is absent or '
        "outside the project; 5xx is a control fault, so see its logs; 3xx: redirects are not "
        "followed; point TESSERA_CONTROL_URL at the final origin.",
    ),
    Entry(
        "MCP-NET-003",
        "doctor",
        "",
        "The credential is enrolled in a different project than TESSERA_PROJECT_ID.",
        "Set TESSERA_PROJECT_ID to the project the credential was enrolled in, or enroll a "
        "credential for the intended project.",
    ),
    Entry(
        "MCP-TOOL-001",
        "client",
        "the connection failed, so the request was not sent",
        "The connection to control was never made, so nothing was applied.",
        "Repeat the identical call with the same idempotency key once control is reachable.",
    ),
    Entry(
        "MCP-TOOL-002",
        "client",
        "the control API may have applied this write",
        "The answer to a write was lost, so its outcome is unknown.",
        "Repeat the identical request with the idempotency key in the message; a new key could "
        "apply it twice.",
    ),
    Entry(
        "MCP-TOOL-003",
        "client",
        "Refused (HTTP 409 outside_delegation)",
        "The request does not meet the delegation's written rule.",
        "Do not retry in a loop; a person decides.",
    ),
    Entry(
        "MCP-TOOL-004",
        "client",
        "Refused (HTTP 409): ",
        "Control refused the request for the reason after the colon.",
        "Fix the request for that reason; do not retry it unchanged.",
    ),
    Entry(
        "MCP-TOOL-005",
        "server",
        "Extra inputs are not permitted for ",  # without "for ", pydantic's own text matches
        "The call used argument names the tool does not accept, and nothing was sent.",
        "Resend using only the accepted arguments the message lists.",
    ),
    Entry(
        "MCP-START-001",
        "server",
        "Tessera MCP configuration/credential reference invalid",
        "The server stopped at startup because a setting or the credential file is invalid.",
        "Run python -m tessera_mcp.doctor as the same user and in the same environment as the "
        "server.",
    ),
    Entry(
        "MCP-START-002",
        "server",
        "scope-gated optional tools were not registered",
        "The server started without its optional tools because it could not read its scopes.",
        "Run python -m tessera_mcp.doctor --probe, fix the cause, then restart the MCP server.",
    ),
    Entry(
        "MCP-START-003",
        "server",
        "installed trading tools were not registered",
        "The server started without the trading tools because control did not confirm the module.",
        "Run python -m tessera_mcp.doctor --probe, check that the credential has modules:read and "
        "that the trading module is enabled, then restart the MCP server.",
    ),
)
_BY_CODE = {entry.code: entry for entry in CATALOG}


@dataclass(frozen=True)
class Check:
    id: str  # "installation" | "configuration" | "credential" | "ca_bundle" | "control_probe"
    status: str  # "pass" | "fail" | "skipped"
    code: str | None
    summary: str
    hint: str | None = None
    detail: str | None = None


def explain(text: str) -> Entry | None:
    """The first catalog entry whose fixed text occurs in ``text``."""
    return next((entry for entry in CATALOG if entry.match and entry.match in text), None)


def _fail(check_id: str, code: str, detail: str | None = None) -> Check:
    entry = _BY_CODE[code]
    return Check(check_id, "fail", code, entry.meaning, entry.hint, detail)


def _skip(check_id: str, summary: str = "not run; an earlier check failed") -> Check:
    return Check(check_id, "skipped", None, summary)


def _config_code(error: ValueError) -> str | None:
    message = str(error)
    return next((e.code for e in CATALOG if e.source == "config" and e.match == message), None)


def _unrecognised(check_id: str) -> Check:
    return Check(
        check_id,
        "fail",
        None,
        "Unrecognised configuration error",
        "Report this; the doctor catalog is behind config.py",
    )


def _endpoint_unparsable() -> bool:
    """``urlsplit`` itself refuses some endpoints, with text that is not config.py's."""
    try:
        urlsplit(os.environ.get("TESSERA_CONTROL_URL", ""))
    except ValueError:
        return True
    return False


def _check_installation() -> Check:
    """Whether the SDK that ``tessera_mcp.server`` imports is present; neither is imported."""
    name = "installation"
    if find_spec("mcp") is None:
        return _fail(name, "MCP-CFG-007")
    return Check(name, "pass", None, "the MCP SDK is installed")


def _check_configuration() -> tuple[Check, Config | None]:
    name = "configuration"
    try:
        config = Config.from_env()
    except ValueError as error:
        code = _config_code(error)
        if code is None and _endpoint_unparsable():
            code = "MCP-CFG-002"
        if code is None:
            return _unrecognised(name), None
        detail = None
        if code == "MCP-CFG-001":
            detail = "unset: " + ", ".join(n for n in REQUIRED_ENV if n not in os.environ)
        return _fail(name, code, detail), None
    return Check(name, "pass", None, "the required settings are present and well formed"), config


def _in_credentials_directory(path: Path) -> bool:
    """Whether config.py's service-manager rule can apply to this file."""
    value = os.environ.get("CREDENTIALS_DIRECTORY", "")
    return os.path.isabs(value) and Path(value) == path.parent


def _is_special(path: Path) -> bool:
    """Neither a regular file nor a symlink; opening one, such as a FIFO, could block forever."""
    try:
        mode = os.lstat(path).st_mode
    except (OSError, ValueError):
        return False
    return not stat.S_ISREG(mode) and not stat.S_ISLNK(mode)


def _observe(path: Path) -> str | None:
    """Why the credential file is refused, from ``lstat`` alone; the file is never opened."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "does not exist"
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return "is a symbolic link"
    if not stat.S_ISREG(info.st_mode):
        return "is not a regular file"
    managed = _in_credentials_directory(path)
    if info.st_uid != os.getuid() and not managed:
        return "is owned by another user"
    # The service manager's root-owned file may be group-readable (0440).
    refused = 0o037 if managed and info.st_uid == 0 else 0o077
    if info.st_mode & refused:
        return "is accessible by group or others"
    if info.st_size > 8192:
        return "is larger than 8192 bytes"
    return None


def _check_credential(config: Config) -> Check:
    name = "credential"
    if _is_special(config.token_file):
        return _fail(name, "MCP-CRED-001", "is not a regular file")
    try:
        config.token()
    except UnicodeDecodeError:  # a ValueError raised by the read, not by config.py
        return _fail(name, "MCP-CRED-003")
    except ValueError as error:
        code = _config_code(error)
        if code is None:
            return _unrecognised(name)
        # MCP-CRED-003 is about content, which lstat cannot explain.
        detail = None if code == "MCP-CRED-003" else _observe(config.token_file)
        return _fail(name, code, detail)
    return Check(name, "pass", None, "the credential file is private and holds one token")


def _check_ca_bundle(config: Config) -> Check:
    name = "ca_bundle"
    if config.ca_file is None:
        return Check(name, "pass", None, "not set; system trust is used")
    try:
        regular = stat.S_ISREG(os.stat(config.ca_file).st_mode)
    except (OSError, ValueError):
        regular = True  # the load below fails and reports it
    if not regular:  # opening one, such as a FIFO, could block forever
        return _fail(name, "MCP-CFG-006", "is not a regular file")
    try:
        ssl.create_default_context(cafile=str(config.ca_file))
    except (OSError, ValueError):  # ssl.SSLError is an OSError
        return _fail(name, "MCP-CFG-006")
    return Check(name, "pass", None, "the CA bundle loads")


def _check_control(config: Config, transport) -> tuple[Check, list[str] | None]:
    """The one read the server makes at startup: ``GET /external-agent/status``."""
    name = "control_probe"
    try:
        import anyio

        from tessera_mcp.client import ControlClient, ControlError
    except ImportError:  # a broken installation; the exception text may name a path
        return (
            Check(
                name,
                "fail",
                None,
                "The Tessera MCP client cannot be imported",
                "Reinstall Tessera in this Python environment.",
            ),
            None,
        )

    async def read():
        with anyio.fail_after(PROBE_DEADLINE_SECONDS):
            return await ControlClient(config, transport=transport).status()

    try:
        answer = anyio.run(read)
    except ControlError as error:
        message = str(error)
        entry = explain(message)
        if entry is None or entry.code != "MCP-NET-002":
            return _fail(name, "MCP-NET-001"), None
        status = re.search(r"\(HTTP (\d{3})\)", message)
        return _fail(name, entry.code, f"HTTP {status[1]}" if status else None), None
    except Exception:  # its text may name the endpoint or a path, so it is never shown
        return _fail(name, "MCP-NET-001"), None
    project = answer.get("project_id") if isinstance(answer, dict) else None
    if isinstance(project, str) and project != config.project_id:
        return _fail(name, "MCP-NET-003"), None
    actions = answer.get("actions") if isinstance(answer, dict) else None
    # Scope names are the only control-supplied text printed, so their shape is checked first.
    if not isinstance(actions, list) or not all(
        isinstance(action, str) and SCOPE_NAME.fullmatch(action) for action in actions
    ):
        return _fail(name, "MCP-NET-001"), None
    detail = f"{len(actions)} scope(s) granted"
    return Check(name, "pass", None, "control accepted the credential", None, detail), sorted(
        actions
    )


def diagnose(*, probe: bool = False, transport=None) -> dict:
    """Run the checks in order; ``transport`` replaces the network in tests."""
    configuration, config = _check_configuration()
    checks = [_check_installation(), configuration]
    actions = None
    if config is None:
        checks += [_skip("credential"), _skip("ca_bundle")]
    else:
        checks += [_check_credential(config), _check_ca_bundle(config)]
    if not probe:
        checks.append(_skip("control_probe", "not run; use --probe to contact control"))
    elif config is None or any(check.status == "fail" for check in checks):
        checks.append(_skip("control_probe"))
    else:
        control, actions = _check_control(config, transport)
        checks.append(control)
    report = {
        "schema": SCHEMA,
        "ok": all(check.status != "fail" for check in checks),
        "checks": [asdict(check) for check in checks],
    }
    if actions is not None:
        report["actions"] = actions
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tessera_mcp.doctor",
        description="Check the Tessera MCP server's settings, or explain one of its errors. "
        "Read-only, and offline unless --probe is given.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="also make the one authenticated read the server makes at startup",
    )
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    lookup = parser.add_mutually_exclusive_group()
    lookup.add_argument("--explain", metavar="TEXT", help="explain an error text and exit")
    lookup.add_argument("--list", action="store_true", help="list every known error and exit")
    return parser


def _print_json(value: dict) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def _public(entry: Entry) -> dict[str, str]:
    return {
        "code": entry.code,
        "source": entry.source,
        "meaning": entry.meaning,
        "hint": entry.hint,
    }


def _run_list(as_json: bool) -> int:
    if as_json:
        _print_json({"schema": SCHEMA, "entries": [_public(entry) for entry in CATALOG]})
    else:
        for entry in CATALOG:
            print(f"{entry.code}  {entry.meaning}")
    return 0


def _run_explain(text: str, as_json: bool) -> int:
    entry = explain(text)
    if as_json:
        _print_json({"schema": SCHEMA, **(_public(entry) if entry else {"code": None})})
    elif entry is None:
        print("No known Tessera MCP error matches that text")
    else:
        print(f"code: {entry.code}\nmeaning: {entry.meaning}\nhint: {entry.hint}")
    return 0 if entry else 1


def _print_report(report: dict) -> None:
    labels = {"pass": "pass", "fail": "FAIL", "skipped": "skip"}
    for check in report["checks"]:
        print(f"[{labels[check['status']]}] {check['id']}: {check['summary']}")
        for field in ("code", "detail", "hint"):
            if check[field]:
                print(f"    {field}: {check[field]}")
    if "actions" in report:
        print("scopes: " + (", ".join(report["actions"]) or "none"))
    problems = sum(check["status"] == "fail" for check in report["checks"])
    print(f"MCP setup has {problems} problem(s)" if problems else "MCP setup OK")


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    arguments = parser.parse_args(argv)
    if arguments.probe and (arguments.list or arguments.explain is not None):
        parser.error("--probe cannot be combined with --explain or --list")
    if arguments.list:
        return _run_list(arguments.json)
    if arguments.explain is not None:
        return _run_explain(arguments.explain, arguments.json)
    report = diagnose(probe=arguments.probe)
    if arguments.json:
        _print_json(report)
    else:
        _print_report(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""One-step interactive owner review of an agent research proposal.

The decision is always typed by a human at a TTY; no flag supplies it. Proposal text
is agent-authored and untrusted. The owner token is never printed, HTTP bodies are
never echoed, and only a loopback origin is contacted.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,200}")
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
UNTRUSTED = "WARNING: the proposal text below is agent-authored, untrusted data."


class ReviewError(RuntimeError):
    """A refusal or transport failure; ``kind``/``retryable`` classify transport failures."""

    def __init__(self, message="", *, kind=None, retryable=False):
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable


READ_TIMEOUT_SECONDS = 30
# Above control's 45 s lock wait (store.CONTROL_BUSY_TIMEOUT_SECONDS), so a write queued
# behind the lock gets control's own answer instead of timing out client-side first.
MUTATING_TIMEOUT_SECONDS = 60
TIMEOUT_ENV = "TESSERA_CLI_TIMEOUT_SECONDS"


def transport_timeout(method, read_default=READ_TIMEOUT_SECONDS):
    """Seconds a CLI waits for control: 60 for writes, the read default otherwise.

    ``TESSERA_CLI_TIMEOUT_SECONDS`` overrides both, clamped to 5-300; an unparsable
    value is ignored.
    """
    override = os.environ.get(TIMEOUT_ENV)
    if override:
        try:
            value = float(override)
        except ValueError:
            value = None
        if value is not None and value == value:  # not NaN
            return min(300.0, max(5.0, value))
    return read_default if str(method).upper() == "GET" else MUTATING_TIMEOUT_SECONDS


def _is_timeout(error):
    return isinstance(error, (TimeoutError, socket.timeout))


def transport_error(error, *, timeout, mutating, key=None):
    """A bounded ReviewError for a failed control call; never names a URL, token or header.

    ``key`` is the idempotency key the call carried (the CLI prints it already); a timed-out
    write names it so the retry reuses it. HTTP errors are relayed by the callers, not here.
    """
    reason = getattr(error, "reason", None) if isinstance(error, urllib.error.URLError) else None
    cause = reason if isinstance(reason, BaseException) else error
    if _is_timeout(cause) or _is_timeout(error):
        seconds = f"{float(timeout):g}"
        message = f"Control service slow (timed out after {seconds} s); "
        if mutating:
            message += "the request may still complete; retry with the same idempotency key"
            if key and IDENTIFIER.fullmatch(str(key)):
                message += f" {key}"
        else:
            message += "safe to retry"
        return ReviewError(message, kind="timeout", retryable=True)
    if isinstance(cause, ConnectionRefusedError):
        return ReviewError("Control service not running or refusing connections", kind="refused")
    if isinstance(error, ValueError) and not isinstance(error, OSError):
        return ReviewError("Control service answered with an unreadable body", kind="bad_body")
    return ReviewError(f"Control service unreachable ({type(cause).__name__})", kind="unreachable")


def error_payload(error):
    """The stderr JSON object for a ReviewError: ``error`` plus ``kind``/``retryable`` if set."""
    payload = {"error": str(error)}
    kind = getattr(error, "kind", None)
    if kind:
        payload["kind"] = kind
    if getattr(error, "retryable", False):
        payload["retryable"] = True
    return payload


def control_origin(value):
    url = urlsplit(value)
    try:
        port = url.port
    except ValueError:
        raise ReviewError("Invalid control URL") from None
    if (
        url.scheme != "http"
        or url.hostname not in LOOPBACK
        or port is None
        or url.username
        or url.password
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
    ):
        raise ReviewError("Control URL must be a loopback http://HOST:PORT origin")
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    return f"http://{host}:{port}"


# Indirections so a test can present root-owned files without needing root.
_fstat = os.fstat
_lstat = os.lstat


def _manager_owner_header(path, info):
    """A service manager's LoadCredential= file: root-owned 0400/0440 (one link, group root's
    or this service's) directly inside an acceptable ``$CREDENTIALS_DIRECTORY``. The rule is
    the single one in ``tessera_agent.remote_reasoning_store``; anywhere else it is refused."""
    from tessera_agent.remote_reasoning_store import manager_directory_ok, manager_file_ok

    value = os.environ.get("CREDENTIALS_DIRECTORY", "")
    if not value or not os.path.isabs(value) or info.st_uid != 0:
        return False
    if Path(os.path.abspath(path)).parent != Path(os.path.abspath(value)):
        return False
    try:
        directory = _lstat(value)
    except OSError:
        return False
    return manager_directory_ok(directory) and manager_file_ok(info)


def read_owner_header(path):
    """Read an owner header file: owned by you and private (no group/other bits), or a
    root-owned 0400/0440 systemd LoadCredential= file directly inside $CREDENTIALS_DIRECTORY.
    Symlinks, non-regular files and anything world-accessible are always refused."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = _fstat(stream.fileno())
            own = info.st_uid == os.geteuid() and not stat.S_IMODE(info.st_mode) & 0o077
            if (
                not stat.S_ISREG(info.st_mode)
                or not (own or _manager_owner_header(path, info))
                or info.st_size > 65536
            ):
                raise ReviewError("Owner header must be a private regular file owned by you")
            text = stream.read(65537).decode().strip()
    except (OSError, UnicodeDecodeError):
        raise ReviewError("Owner header file is unreadable") from None
    name, _, value = text.partition(": ")
    if name != "Authorization" or not value.startswith("Bearer ") or "\n" in value:
        raise ReviewError("Owner header file is malformed")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LocalTransport:
    """Callable (method, path, body, key) -> (status, json-or-None); never exposes bodies."""

    def __init__(self, origin, authorization, identity=None):
        self.origin = origin
        self.authorization = authorization
        self.identity = identity  # an owner_identity.OwnerIdentity; its headers go on every call
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def request_headers(self, key=None):
        from .owner_identity import identity_headers

        headers = {"Authorization": self.authorization, "Content-Type": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        return headers | identity_headers(self.identity)

    def __call__(self, method, path, body=None, key=None):
        headers = self.request_headers(key)
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.origin + path, data=data, headers=headers, method=method
        )
        timeout = transport_timeout(method, read_default=15)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return response.status, _json(response.read(1048577))
        except urllib.error.HTTPError as error:
            return error.code, None
        except Exception as error:
            raise transport_error(
                error, timeout=timeout, mutating=method != "GET", key=key
            ) from None


def _json(raw):
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _identifier(value):
    if not IDENTIFIER.fullmatch(value or ""):
        raise ReviewError("Invalid identifier")
    return value


def _text(value):
    """Neutralize terminal control characters in agent-authored text."""
    return "".join(c if c in "\n " or c.isprintable() else "?" for c in str(value))


def format_proposal(record):
    payload = record.get("payload") or {}
    proposal = payload.get("proposal") or {}
    provenance = payload.get("provenance") or {}
    lines = [
        UNTRUSTED,
        f"Proposal:    {record.get('id')}",
        f"Kind:        {record.get('kind')} / {proposal.get('kind')}",
        f"Project:     {record.get('project_id')}",
        f"Credential:  {record.get('credential_id', '(not reported)')}",
        f"Proposer:    principal {record.get('actor_id')}",
        f"Provenance:  client={provenance.get('client')} model={provenance.get('model')} "
        f"session={provenance.get('session_id')} (caller-attested)",
        f"Digest:      {record.get('digest')}",
        f"Created:     {record.get('created_at')}",
        "Proposal body:",
        _text(json.dumps(proposal, indent=2, sort_keys=True)),
        f"Status:      {status_line(record)}",
    ]
    return "\n".join(lines)


def decided(record):
    return record.get("promotion") is not None or record.get("decline") is not None


def status_line(record):
    if record.get("promotion") is not None:
        resource = (record["promotion"].get("resource") or {}).get("id")
        return f"PROMOTED (resource {resource})"
    if record.get("decline") is not None:
        decline = record["decline"]
        return f"DECLINED at {decline.get('created_at')}: {_text(decline.get('rationale'))}"
    return "pending owner decision"


def _fetch(transport, proposal_id):
    status, record = transport("GET", f"/agent-research-proposals/{proposal_id}")
    if status != 200 or record is None:
        raise ReviewError(f"Could not read proposal (HTTP {status})")
    return record


def review(
    transport,
    proposal_id,
    *,
    input_fn=input,
    isatty=lambda: sys.stdin.isatty(),
    out=print,
    key_fn=lambda: secrets.token_hex(16),
):
    """Returns a process exit code: 0 done/skipped, 1 failure, 2 not interactive."""
    _identifier(proposal_id)
    record = _fetch(transport, proposal_id)
    out(format_proposal(record))
    if decided(record):
        return 0
    if not isatty():
        out("Refusing: an interactive terminal is required; no decision recorded.")
        return 2
    choice = input_fn("Decision [approve/decline/skip]: ").strip().lower()
    digest = record["digest"]
    if choice == "approve":
        typed = input_fn(f"Type the first 8 characters of the digest ({digest[:8]}) to confirm: ")
        if typed.strip() != digest[:8]:
            out("Digest confirmation did not match; nothing recorded.")
            return 1
        status, result = transport(
            "POST",
            f"/agent-research-proposals/{proposal_id}/promote",
            {"expected_revision": 1, "expected_digest": digest},
            key_fn(),
        )
        if status not in {200, 201} or result is None:
            out(f"Approval failed (HTTP {status}); nothing further recorded.")
            return 1
        resource = (result.get("resource") or {}).get("id")
        out(f"Approved: created {result.get('kind')} {resource}. Execution is not authorized.")
        return 0
    if choice == "decline":
        rationale = input_fn("Rationale for declining: ").strip()
        if not rationale:
            out("A non-empty rationale is required; nothing recorded.")
            return 1
        status, result = transport(
            "POST",
            f"/agent-research-proposals/{proposal_id}/decline",
            {"expected_revision": 1, "expected_digest": digest, "rationale": rationale},
            key_fn(),
        )
        if status not in {200, 201} or result is None:
            out(f"Decline failed (HTTP {status}); nothing recorded.")
            return 1
        out(f"Declined proposal {proposal_id} at {result.get('created_at')}.")
        return 0
    out("Skipped; nothing recorded.")
    return 0


def list_proposals(transport, project_id, *, out=print):
    _identifier(project_id)
    status, result = transport("GET", f"/projects/{project_id}/agent-workflow-proposals?limit=200")
    if status != 200 or result is None:
        raise ReviewError(f"Could not list proposals (HTTP {status})")
    for record in result.get("proposals", []):
        kind = (record.get("payload", {}).get("proposal") or {}).get("kind")
        out(f"{record['id']}  {kind}  {record['created_at']}  {status_line(record)}")
    return 0


def add_agent_proposal_commands(subcommands):
    command = subcommands.add_parser(
        "agent-proposal", help="human review of agent research proposals (interactive)"
    )
    actions = command.add_subparsers(dest="proposal_action", required=True)
    for name in ("review", "list"):
        sub = actions.add_parser(name)
        if name == "review":
            sub.add_argument("proposal_id")
        else:
            sub.add_argument("--project-id", required=True)
        sub.add_argument("--owner-header", type=Path, required=True)
        sub.add_argument("--control-url", default="http://127.0.0.1:8765")


def run_agent_proposal(arguments, transport_factory=LocalTransport, **io):
    try:
        origin = control_origin(arguments.control_url)
        transport = transport_factory(origin, read_owner_header(arguments.owner_header))
        if arguments.proposal_action == "review":
            return review(transport, arguments.proposal_id, **io)
        return list_proposals(transport, arguments.project_id)
    except ReviewError as error:
        print(str(error), file=sys.stderr)
        return 1

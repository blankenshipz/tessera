"""Narrow configuration and probe state for one control-plane process."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import logging
import re
import sqlite3
import ssl
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from tessera_agent.coordinator import ProviderDisabledCoordinatorConsumer
from tessera_agent.facade import AgentCredential, AstraAgentFacade

from .connection_reuse import checkout
from .migrations import LATEST_SCHEMA_VERSION
from .store import DATABASE_NAME

_log = logging.getLogger(__name__)

_LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]", "testserver")


@dataclass(frozen=True)
class DeploymentConfig:
    """Serving configuration deliberately separate from authority stored in SQLite."""

    trusted_hosts: tuple[str, ...]
    public_origin: str | None
    profile: str

    @classmethod
    def local(cls) -> DeploymentConfig:
        return cls(trusted_hosts=_LOCAL_HOSTS, public_origin=None, profile="local-loopback-v1")

    @classmethod
    def remote(cls, trusted_hosts: list[str], public_origin: str | None) -> DeploymentConfig:
        hosts = tuple(dict.fromkeys(host.lower() for host in trusted_hosts))
        if not hosts or any(not _valid_host(host) for host in hosts):
            raise ValueError("remote serving requires explicit concrete --trusted-host values")
        if public_origin is None:
            raise ValueError("remote serving requires an explicit HTTPS --public-origin")
        if any(
            character.isspace() or ord(character) < 32 or ord(character) == 127
            for character in public_origin
        ):
            raise ValueError("--public-origin must not contain whitespace or control characters")
        parsed = urlsplit(public_origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or "?" in public_origin
            or "#" in public_origin
            or parsed.netloc.endswith(":")
            or (parsed.port is not None and not 1 <= parsed.port <= 65535)
        ):
            raise ValueError(
                "--public-origin must be an HTTPS origin without credentials or a path"
            )
        origin_host = parsed.hostname.lower()
        if origin_host not in {_host_without_brackets(host) for host in hosts}:
            raise ValueError("--public-origin host must be listed in --trusted-host")
        return cls(
            trusted_hosts=hosts,
            public_origin=public_origin.rstrip("/"),
            profile="remote-lab-v1",
        )


def serving_config(
    bind_host: str, trusted_hosts: list[str] | None, public_origin: str | None
) -> DeploymentConfig:
    """Keep the established loopback invocation safe unless remote mode is explicit."""

    if bind_host in {"127.0.0.1", "::1"} and not trusted_hosts and public_origin is None:
        return DeploymentConfig.local()
    return DeploymentConfig.remote(trusted_hosts or [], public_origin)


def backend_status(state_dir: Path) -> dict[str, str | None]:
    """Read only the minimal durable state needed by an unauthenticated probe.

    A running process may encounter an on-disk schema rollback or a held restore
    after startup.  The API gate uses this same result before admitting requests
    (through ``RequestGate``, which tolerates a short lock wait; ADR 0267).
    """

    return _backend_probe(state_dir)[0]


_FileIdentity = tuple[int, int]


def _probe_connection(database: Path) -> sqlite3.Connection:
    """Read-only, 2 s lock wait. Reused per thread like the store's connections: each SELECT
    is its own read transaction, so the probe still reads the currently committed state."""

    def connect(check_same_thread: bool) -> sqlite3.Connection:
        return sqlite3.connect(
            f"file:{database}?mode=ro",
            uri=True,
            timeout=2,
            check_same_thread=check_same_thread,
        )

    if set("%?#") & set(str(database)):  # the URI may name another file than the path does
        return connect(True)
    return checkout(database, "probe", 2, connect)


def _backend_probe(
    state_dir: Path,
) -> tuple[dict[str, str | None], _FileIdentity | None, int | None]:
    """``backend_status`` plus the database file identity and, when the read ran out of lock
    wait (SQLITE_BUSY/SQLITE_LOCKED), its SQLite error code; otherwise None."""

    database = state_dir / DATABASE_NAME
    identity: _FileIdentity | None = None
    try:
        state = state_dir.lstat()
        parent = state_dir.parent.lstat()
        if (
            not stat.S_ISDIR(state.st_mode)
            or stat.S_ISLNK(state.st_mode)
            or not stat.S_ISDIR(parent.st_mode)
            or stat.S_ISLNK(parent.st_mode)
        ):
            raise ValueError("state directory is not safe")
        info = database.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ValueError("state database is not a regular file")
        identity = (info.st_dev, info.st_ino)
        connection = _probe_connection(database)
        try:
            schema = connection.execute(
                "SELECT schema_version FROM schema_meta WHERE singleton=1"
            ).fetchone()
            recovery = connection.execute(
                "SELECT state, incarnation FROM control_recovery WHERE singleton=1"
            ).fetchone()
        finally:
            connection.close()
    except (OSError, sqlite3.Error, ValueError) as error:
        code = getattr(error, "sqlite_errorcode", None)
        busy = (
            code
            if isinstance(error, sqlite3.OperationalError)
            and type(code) is int
            and code & 0xFF in _LOCK_CODES
            else None
        )
        unavailable = {"status": "unready", "reason": "state_unavailable", "backend_identity": None}
        return unavailable, identity, busy
    if schema is None or schema[0] != LATEST_SCHEMA_VERSION:
        return (
            {"status": "unready", "reason": "schema_mismatch", "backend_identity": None},
            identity,
            None,
        )
    if recovery is None or recovery[0] != "active":
        return (
            {"status": "unready", "reason": "recovery_hold", "backend_identity": None},
            identity,
            None,
        )
    backend = hashlib.sha256(str(recovery[1]).encode("utf-8")).hexdigest()[:24]
    return {"status": "ready", "reason": None, "backend_identity": backend}, identity, None


# SQLITE_BUSY and SQLITE_LOCKED (primary codes; extended codes keep them in the low byte).
_LOCK_CODES = frozenset({5, 6})
# How old a fresh "ready" verdict may be when the request gate reuses it because the probe ran
# out of lock wait (ADR 0267). Observed reader lockouts reached ~35 s; 60 s covers them.
REQUEST_GATE_LOCKED_REUSE_SECONDS = 60.0
_GATE_LOG_INTERVAL_SECONDS = 5.0


class RequestGate:
    """The API request gate's verdict: ``backend_status``, tolerating a lock-out of readers.

    The control database is in rollback-journal mode, so while a writer holds the PENDING or
    EXCLUSIVE lock (a cache spill mid-transaction, or a COMMIT waiting for readers) every new
    reader waits, and the gate's 2 s probe used to turn that wait into 503 "Control plane is not
    ready." for every request. Only when the probe fails with SQLITE_BUSY/SQLITE_LOCKED, the
    database file is the same file (device and inode) the last fresh probe read, and that probe
    said ``ready`` at most ``reuse_seconds`` ago, the gate reuses that verdict. Every other
    failure (missing or replaced file, I/O error, schema mismatch, held recovery) is answered
    fresh as before. The admitted request still reads and writes through its own connection,
    waits out the lock there, and re-checks authority, recovery state and fences in its own
    transaction; nothing it returns comes from the reused verdict.
    """

    def __init__(
        self,
        state_dir: Path,
        *,
        reuse_seconds: float = REQUEST_GATE_LOCKED_REUSE_SECONDS,
        clock=time.monotonic,
        probe=_backend_probe,
    ) -> None:
        self.state_dir = state_dir
        self.reuse_seconds = reuse_seconds
        self.clock = clock
        self._probe = probe
        self._lock = threading.Lock()
        self._ready: tuple[float, _FileIdentity, dict[str, str | None]] | None = None
        self._logged_at: float | None = None
        # Counts fresh refusals; a "ready" whose probe started before the latest refusal is stale.
        self._refusals = 0

    def status(self) -> dict[str, str | None]:
        with self._lock:
            refusals_at_start = self._refusals
        started = self.clock()
        status, identity, busy = self._probe(self.state_dir)
        now = self.clock()
        with self._lock:
            if status["status"] == "ready" and identity is not None:
                # Freshness is when the probe started, not when it ended, and a "ready" that a
                # concurrent probe's refusal overtook is not remembered (ADR 0267).
                if self._refusals == refusals_at_start:
                    self._ready = (started, identity, status)
                return status
            if status["status"] == "ready":
                return status
            reused = None
            if busy is not None and identity is not None and self._ready is not None:
                seen_at, seen_identity, seen_status = self._ready
                if seen_identity == identity and 0 <= now - seen_at <= self.reuse_seconds:
                    reused = (seen_at, seen_status)
            if status["reason"] != "state_unavailable" or busy is None:
                # A fresh refusal other than a lock wait clears the remembered verdict.
                self._ready = None
                self._refusals += 1
            log_now = self._logged_at is None or now - self._logged_at >= _GATE_LOG_INTERVAL_SECONDS
            if busy is not None and log_now:
                self._logged_at = now
        if busy is not None and log_now:
            # Names a reader lock-out without any SQL, row data or secret (ADR 0267).
            _log.warning(
                "request_gate_lock_wait sqlite_errorcode=%s probe_ms=%.0f verdict=%s age_ms=%s",
                busy,
                (now - started) * 1000,
                "reused_ready" if reused is not None else "refused",
                "-" if reused is None else f"{(now - reused[0]) * 1000:.0f}",
            )
        return reused[1] if reused is not None else status


def readiness_status(
    state_dir: Path,
    *,
    runner_ticked: bool | None = None,
    providers_registered: bool | None = None,
) -> dict[str, str | None]:
    """``backend_status`` plus the in-memory conditions only the readiness probe adds.

    ``runner_ticked`` is None when the app runs no in-process campaign runner (nothing to
    wait for), else whether a runner tick has completed since start. ``providers_registered``
    is None when the app was not started by ``tessera serve``, else whether provider
    registration finished. The request gate keeps using ``backend_status`` alone."""

    status = backend_status(state_dir)
    if status["status"] != "ready":
        return status
    if providers_registered is False:
        return {**status, "status": "unready", "reason": "providers_unregistered"}
    if runner_ticked is False:
        return {**status, "status": "unready", "reason": "runner_not_ticked"}
    return status


def _valid_host(host: str) -> bool:
    # Match Host allowlist syntax, not URLs, ports, wildcard or userinfo syntax.
    if host.startswith("[") and host.endswith("]"):
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return False
        return "%" not in host
    if len(host) > 253:
        return False
    return all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) is not None
        for label in host.split(".")
    )


def _host_without_brackets(host: str) -> str:
    return host.removeprefix("[").removesuffix("]")


"""Opt-in, provider-disabled coordinator process for a separately hosted control API.

Requires an existing project-scoped agent credential, a private TLS endpoint and
an operator-provisioned CA. Never creates authority or starts a provider.
"""


class Response:
    def __init__(self, status_code: int, body: bytes) -> None:
        self.status_code = status_code
        self.body = body

    def json(self) -> dict:
        return json.loads(self.body)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        # A redirect must never forward a scoped bearer to another endpoint.
        return None


class ControlClient:
    def __init__(self, origin: str, ca_file: Path, timeout: float = 5) -> None:
        parsed = urllib.parse.urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
            or origin.endswith(":")
        ):
            raise ValueError(
                "A concrete HTTPS control origin without path or credentials is required"
            )
        self.origin = origin
        self.context = ssl.create_default_context(cafile=str(ca_file))
        self.timeout = timeout
        # Do not allow ambient HTTP(S)_PROXY to redirect a bearer-bearing request.
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=self.context),
            _NoRedirect(),
        )

    def _request(
        self,
        method: str,
        path: str,
        headers: dict,
        body: dict | None = None,
        params: dict | None = None,
    ) -> Response:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Control path must be relative to the configured origin")
        url = self.origin + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                **headers,
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return Response(response.status, response.read(1_048_577))
        except urllib.error.HTTPError as error:
            return Response(error.code, error.read(1_048_577))

    def get(self, path: str, *, headers: dict, params: dict | None = None) -> Response:
        return self._request("GET", path, headers, params=params)

    def post(self, path: str, *, headers: dict, json: dict) -> Response:
        return self._request("POST", path, headers, json)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--ca-file", required=True, type=Path)
    parser.add_argument("--credential-file", required=True, type=Path)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--poll-seconds", type=float, default=5)
    parser.add_argument("--max-cycles", type=int, default=0, help="0: run until stopped")
    args = parser.parse_args()
    if not 1 <= args.poll_seconds <= 60 or args.max_cycles < 0:
        parser.error("poll interval must be 1..60 and max cycles nonnegative")
    client = ControlClient(args.origin, args.ca_file)
    # Kubernetes projected Secret files are symlinks to read-only 0440 files.
    # This is a deliberate mounted-secret boundary, not an arbitrary host path.
    if args.credential_file.parent != Path("/run/secrets/tessera"):
        parser.error("credential must be mounted under /run/secrets/tessera")
    token = args.credential_file.read_bytes()[:4097]
    if len(token) > 4096 or not token or b"\n" in token.strip():
        parser.error("credential is missing or invalid")
    try:
        credential = token.decode("ascii").strip()
    except UnicodeDecodeError:
        parser.error("credential is invalid")
    facade = AstraAgentFacade(client, AgentCredential(token=credential, project_id=args.project_id))
    consumer = ProviderDisabledCoordinatorConsumer(client, credential, facade)
    for _ in range(args.max_cycles) if args.max_cycles else iter(int, 1):
        consumer.run_once()
        if args.max_cycles != 1:
            time.sleep(args.poll_seconds)


if __name__ == "__main__":
    main()

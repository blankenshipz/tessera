"""The broker's local service: newline-delimited JSON over a Unix socket.

Request: ``{"id": ..., "op": ..., "params": {...}}``. Answer: ``{"id": ..., "ok": true, "result":
{...}}`` or ``{"id": ..., "ok": false, "error": {"code", "message", "request_sent", "details"}}``.

Only the user running the broker can open the socket (mode 0600). A request names a sealed secret
and never carries one. The service keeps no state between requests and opens no database.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import stat
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

from ._json import canonical_json, strict_loads
from .client import DEFAULT_TIMEOUT, McpBrokerClient
from .envelope import (
    SERVICE_OWNER,
    ConnectionSecretRef,
    EnvelopeCustodyProtocol,
    SecretToken,
    UnavailableCustody,
)
from .errors import BrokerError, InternalError, InvalidRequest, ResponseTooLarge
from .snapshot import ConnectorSnapshot
from .ssrf import ConnectorEndpoint, LocalProxy
from .validation import check_principal_kind

MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_CONNECTIONS = 32
IDLE_TIMEOUT = 300.0
WRITE_TIMEOUT = 30.0
MAX_REQUEST_ID_LENGTH = 200

Params = dict[str, Any]
TransportFactory = Callable[[ConnectorEndpoint], httpx.AsyncBaseTransport]


def _fields(value: Any, what: str, required: set[str], optional: set[str] | None = None) -> Params:
    """An object with exactly the named fields; absent optional ones become None."""
    optional = optional or set()
    if not isinstance(value, dict) or not required <= set(value) <= required | optional:
        raise InvalidRequest(
            f"{what} must have its declared fields only",
            details={"required": sorted(required), "optional": sorted(optional)},
        )
    return {**dict.fromkeys(optional), **value}


def _text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        raise InvalidRequest(f"{what} must be a short non-empty string")
    return value


class BrokerService:
    """Runs the operations. ``transport_factory`` exists for tests; no CLI option sets it."""

    def __init__(
        self,
        *,
        custody: EnvelopeCustodyProtocol | None = None,
        proxy: LocalProxy | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        transport_factory: TransportFactory | None = None,
    ) -> None:
        self._custody = custody if custody is not None else UnavailableCustody()
        self._proxy = proxy
        self._timeout = timeout
        self._transport_factory = transport_factory
        self._operations: Mapping[str, Callable[[Any], Awaitable[Params]]] = {
            "ping": self._ping,
            "health": self._health,
            "capture_snapshot": self._capture_snapshot,
            "health_check": self._health_check,
            "call_tool": self._call_tool,
        }

    async def handle_line(self, line: bytes) -> bytes:
        """One request in, one encoded answer out. Raises only on cancellation."""
        request_id: str | int | None = None
        try:
            try:
                request = strict_loads(line)
            except ValueError:
                raise InvalidRequest("the request is not valid JSON") from None
            if isinstance(request, dict):
                candidate = request.get("id")
                if type(candidate) is int or (
                    isinstance(candidate, str) and len(candidate) <= MAX_REQUEST_ID_LENGTH
                ):
                    request_id = candidate
            request = _fields(request, "a request", {"id", "op"}, {"params"})
            if request_id is None:
                raise InvalidRequest("the request id must be an integer or a short string")
            operation = request["op"]
            if not isinstance(operation, str) or operation not in self._operations:
                raise InvalidRequest("unknown operation")
            result = await self._operations[operation](request["params"] or {})
            answer = canonical_json({"id": request_id, "ok": True, "result": result})
            if len(answer) > MAX_RESPONSE_BYTES:
                raise ResponseTooLarge(
                    "the answer is too large for the local socket", request_sent=True
                )
            return answer
        except BrokerError as error:
            return error_line(error, request_id)
        except Exception as error:
            # The class only: the text could quote an argument or an upstream answer.
            print(f"tessera-mcp-broker: internal error: {type(error).__name__}", file=sys.stderr)
            # Unknown fault, unknown progress: a caller must not take this for "nothing happened".
            return error_line(
                InternalError("the broker failed internally", request_sent=True), request_id
            )

    # --- Operations ----------------------------------------------------------------------------

    async def _ping(self, params: Any) -> Params:
        _fields(params, "params", set())
        return {"status": "ok"}

    async def _health(self, params: Any) -> Params:
        """The broker's own condition. It says nothing about any connector."""
        _fields(params, "params", set())
        return {
            "status": "ok",
            "custody_available": bool(self._custody.available),
            "egress": "direct" if self._proxy is None else "proxy",
        }

    async def _capture_snapshot(self, params: Any) -> Params:
        given = _fields(params, "params", {"connector"}, {"secret_ref", "aliases", "pinned"})
        aliases = given["aliases"]
        if aliases is not None and not (
            isinstance(aliases, dict) and all(isinstance(name, str) for name in aliases.values())
        ):
            raise InvalidRequest("aliases must map upstream names to exposed names")
        pinned = None if given["pinned"] is None else ConnectorSnapshot.from_dict(given["pinned"])
        async with await self._client(given["connector"], given["secret_ref"]) as client:
            snapshot = await client.capture_snapshot(aliases=aliases, pinned=pinned)
        return {"snapshot": snapshot.as_dict()}

    async def _health_check(self, params: Any) -> Params:
        given = _fields(params, "params", {"connector", "snapshot"}, {"secret_ref"})
        pinned = ConnectorSnapshot.from_dict(given["snapshot"])
        async with await self._client(given["connector"], given["secret_ref"]) as client:
            return (await client.health_check(pinned)).as_dict()

    async def _call_tool(self, params: Any) -> Params:
        given = _fields(
            params,
            "params",
            {"connector", "snapshot", "tool", "arguments", "principal_kind"},
            {"secret_ref"},
        )
        kind = check_principal_kind(given["principal_kind"])
        reference = given["secret_ref"]
        if isinstance(reference, dict):
            # The result is labelled with this kind, so it must agree with the secret's owner.
            owned_by_service = reference.get("owner_principal_id") == SERVICE_OWNER
            if owned_by_service != (kind == "service_account"):
                raise InvalidRequest("principal_kind does not match the owner of the secret")
        tool = _text(given["tool"], "tool")
        pinned = ConnectorSnapshot.from_dict(given["snapshot"])
        async with await self._client(given["connector"], reference) as client:
            result = await client.call_tool(pinned, tool, given["arguments"], principal_kind=kind)
        return result.as_dict()

    async def _client(self, connector: Any, secret_ref: Any) -> McpBrokerClient:
        given = _fields(
            connector,
            "connector",
            {"connector_id", "connector", "endpoint_url", "egress_allowlist"},
            {"oauth_metadata_digest"},
        )
        endpoint = ConnectorEndpoint.parse(given["endpoint_url"], given["egress_allowlist"])
        factory = self._transport_factory
        return McpBrokerClient(
            endpoint,
            connector_id=_text(given["connector_id"], "connector_id"),
            connector=_text(given["connector"], "connector"),
            token=await self._open_secret(secret_ref),
            oauth_metadata_digest=given["oauth_metadata_digest"],
            proxy=self._proxy,
            timeout=self._timeout,
            transport=None if factory is None else factory(endpoint),
        )

    async def _open_secret(self, value: Any) -> SecretToken | None:
        """None only when the caller names no secret. A secret that cannot be opened refuses."""
        if value is None:
            return None
        fields = {"org_id", "connection_id", "owner_principal_id", "secret_version"}
        reference = ConnectionSecretRef(**_fields(value, "secret_ref", fields))
        return await asyncio.to_thread(self._custody.open_secret, reference)


def error_line(error: BrokerError, request_id: str | int | None) -> bytes:
    return canonical_json({"id": request_id, "ok": False, "error": error.as_dict()})


# --- Socket ------------------------------------------------------------------------------------


def _bind_private_socket(path: Path) -> socket.socket:
    """Bind a 0600 socket, replacing only a dead socket and never any other file."""
    try:
        parent = path.parent.stat()
    except OSError:
        raise InvalidRequest("the socket directory does not exist") from None
    if parent.st_uid not in (0, os.geteuid()) or parent.st_mode & 0o022:
        raise InvalidRequest("only the broker's user may be able to write to the socket directory")
    with contextlib.suppress(FileNotFoundError):
        if not stat.S_ISSOCK(path.lstat().st_mode):
            raise InvalidRequest("the socket path exists and is not a socket")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            try:
                probe.connect(str(path))
            except ConnectionRefusedError:
                path.unlink()
            except OSError:
                raise InvalidRequest("the state of the existing socket is unclear") from None
            else:
                raise InvalidRequest("another broker is already serving this socket")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # The mask makes the socket private from the moment it exists, not only after the chmod.
    previous = os.umask(0o177)
    try:
        listener.bind(str(path))
        os.chmod(path, 0o600)
    except OSError:
        listener.close()
        raise InvalidRequest("the socket could not be created at this path") from None
    finally:
        os.umask(previous)
    return listener


class BrokerServer:
    """Serves a ``BrokerService``. Each connection has one request in progress at a time."""

    def __init__(self, service: BrokerService, path: Path | str) -> None:
        self._service = service
        self._path = Path(path)
        self._server: asyncio.Server | None = None
        self._identity: tuple[int, int] | None = None
        self._connections: set[asyncio.Task[Any]] = set()

    async def start(self) -> None:
        listener = _bind_private_socket(self._path)
        status = self._path.lstat()
        self._identity = (status.st_dev, status.st_ino)
        self._server = await asyncio.start_unix_server(
            self._connected, sock=listener, limit=MAX_REQUEST_BYTES
        )

    async def close(self) -> None:
        """Stop listening and cancel open requests. A cancelled call gets no answer, so its
        caller must treat it as uncertain."""
        if self._server is None:
            return
        server, self._server = self._server, None
        server.close()
        for task in tuple(self._connections):
            task.cancel()
        await asyncio.gather(*self._connections, return_exceptions=True)
        await server.wait_closed()
        with contextlib.suppress(FileNotFoundError):
            status = self._path.lstat()
            if (status.st_dev, status.st_ino) == self._identity:
                self._path.unlink()

    async def __aenter__(self) -> BrokerServer:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        try:
            if len(self._connections) >= MAX_CONNECTIONS:
                await self._write(writer, error_line(InvalidRequest("too many connections"), None))
                return
            self._connections.add(task)
            await self._serve(reader, writer)
        except (OSError, TimeoutError, asyncio.CancelledError):
            pass  # The peer left or stalled, or the server is closing.
        finally:
            self._connections.discard(task)
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            try:
                async with asyncio.timeout(IDLE_TIMEOUT):
                    line = await reader.readuntil(b"\n")
            except asyncio.IncompleteReadError:
                return  # Closed, perhaps inside a line. A partial request is never run.
            except asyncio.LimitOverrunError:
                await self._write(
                    writer, error_line(InvalidRequest("the request is too large"), None)
                )
                return
            await self._write(writer, await self._service.handle_line(line))

    @staticmethod
    async def _write(writer: asyncio.StreamWriter, line: bytes) -> None:
        writer.write(line + b"\n")
        async with asyncio.timeout(WRITE_TIMEOUT):
            await writer.drain()


async def serve(service: BrokerService, path: Path | str) -> None:
    """Serve until SIGINT or SIGTERM."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, stop.set)
    async with BrokerServer(service, path):
        print(f"tessera-mcp-broker: serving on {path}", file=sys.stderr, flush=True)
        await stop.wait()


__all__ = [
    "MAX_REQUEST_BYTES",
    "MAX_RESPONSE_BYTES",
    "BrokerServer",
    "BrokerService",
    "serve",
]

"""Outbound MCP client: Streamable HTTP, tools only, one request at a time.

Nothing is retried. Once a ``tools/call`` may have left this process, no definite answer means
``ToolCallUncertain``. The server's ``instructions`` text is discarded in the handshake.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from ._json import canonical_json, strict_loads
from .envelope import SecretToken
from .errors import (
    BrokerError,
    InvalidRequest,
    ProtocolViolation,
    RedirectRefused,
    ResponseTooLarge,
    ServerRequestRefused,
    SnapshotDriftDetected,
    ToolCallUncertain,
    UpstreamHttpError,
    UpstreamRpcError,
    UpstreamUnavailable,
)
from .snapshot import (
    MAX_TOOLS,
    ConnectorSnapshot,
    DriftReport,
    build_snapshot_bounded,
    detect_drift,
)
from .ssrf import (
    SEND_STATE,
    ConnectorEndpoint,
    EgressAllowlist,
    LocalProxy,
    PinnedTransport,
    SendState,
)
from .validation import (
    check_principal_kind,
    sanitize_result,
    scan_for_token_echo,
    validate_arguments_bounded,
)

LATEST_PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({LATEST_PROTOCOL_VERSION, "2025-06-18", "2025-03-26"})
DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_LIST_PAGES = 64
CLIENT_INFO = {"name": "tessera-mcp-broker", "version": "1"}
# As in ``tessera_agent.mcp_tool_bridge``: error codes that mean "no answer", not "refused".
_UNCERTAIN_RPC_CODES = frozenset({-32000, -32001, 408})
_SESSION_ID = re.compile(r"[!-~]{1,1024}")
_LINE_END = re.compile(rb"\r\n|\r|\n")
_TOOLS_CHANGED = "notifications/tools/list_changed"


class _NoAnswer(Exception):
    """The exchange ended without a definite answer. ``reason`` is a broker-written phrase."""

    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class HealthReport:
    """A completed handshake and listing. An unreachable server raises instead."""

    drift: DriftReport
    live: ConnectorSnapshot

    def as_dict(self) -> dict[str, Any]:
        """``live_snapshot`` is present only when it needs review."""
        return {
            "reachable": True,
            "drift": self.drift.as_dict(),
            "live_snapshot": self.live.as_dict() if self.drift.has_drift else None,
        }


@dataclass(frozen=True)
class ToolCallResult:
    """``payload`` is the untrusted wrapper. The rest is the broker's own record of the call."""

    payload: dict[str, Any]
    is_error: bool
    truncated: bool
    dropped_items: int
    upstream_tool_name: str
    tool_sha256: str
    tools_changed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "payload": self.payload,
            "is_error": self.is_error,
            "truncated": self.truncated,
            "dropped_items": self.dropped_items,
            "upstream_tool_name": self.upstream_tool_name,
            "tool_sha256": self.tool_sha256,
            "tools_changed": self.tools_changed,
        }


def _strings(value: Any) -> Iterator[str]:
    """Every string in a JSON value, object keys included."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            stack += [*item.keys(), *item.values()]
        elif isinstance(item, list):
            stack += item


async def _sse_messages(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """The data of each ``message`` event. An event the stream cuts short is dropped."""
    pending = bytearray()
    data: list[bytes] = []
    event = b""
    after_cr = False
    async for chunk in chunks:
        if after_cr and chunk.startswith(b"\n"):
            chunk = chunk[1:]  # The second half of a CRLF that two chunks shared.
            after_cr = False
        if not chunk:
            continue
        after_cr = chunk.endswith(b"\r")
        pending += chunk
        if b"\n" not in chunk and b"\r" not in chunk:
            continue
        *lines, rest = _LINE_END.split(bytes(pending))
        pending = bytearray(rest)
        for line in lines:
            if not line:
                if any(data) and event in (b"", b"message"):
                    yield b"\n".join(data)
                data, event = [], b""
                continue
            name, _, value = line.removeprefix(b"\xef\xbb\xbf").partition(b":")
            value = value.removeprefix(b" ")
            if name == b"data":
                data.append(value)
            elif name == b"event":
                event = value


class McpBrokerClient:
    """One session with one connector. Use as an async context manager, one operation at a time.

    ``transport`` exists for tests. Without it every connection goes through ``PinnedTransport``,
    directly or through the forced local proxy.
    """

    def __init__(
        self,
        endpoint: ConnectorEndpoint,
        *,
        connector_id: str,
        connector: str,
        token: SecretToken | None = None,
        oauth_metadata_digest: str | None = None,
        proxy: LocalProxy | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not timeout > 0 or max_response_bytes < 1:
            raise InvalidRequest("client limits must be positive")
        self._endpoint = endpoint
        self._connector_id = connector_id
        self._connector = connector
        self._token = token
        self._oauth_metadata_digest = oauth_metadata_digest
        self._timeout = float(timeout)
        self._max_response_bytes = max_response_bytes
        # The allowlist may also name OAuth hosts. The bearer token goes to the endpoint only.
        only_endpoint = EgressAllowlist.parse([f"{endpoint.host}:443"])
        self._http = httpx.AsyncClient(
            transport=transport or PinnedTransport(only_endpoint, proxy=proxy),
            trust_env=False,
            follow_redirects=False,
            timeout=self._timeout,
        )
        self._next_id = 0
        self._session_id: str | None = None
        self._protocol_version: str | None = None
        self._server_info: dict[str, Any] | None = None
        self._verified_sha256: str | None = None
        self._tools_changed = False

    async def __aenter__(self) -> McpBrokerClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # --- Operations ----------------------------------------------------------------------------

    async def capture_snapshot(
        self,
        *,
        aliases: Mapping[str, str] | None = None,
        pinned: ConnectorSnapshot | None = None,
    ) -> ConnectorSnapshot:
        """Handshake and ``tools/list`` only. No tool is called."""
        if self._server_info is None:
            await self._handshake()
        self._tools_changed = False
        tools = await self._list_tools()
        # In a child process with a time limit: the server wrote the schemas.
        snapshot = await build_snapshot_bounded(
            connector_id=self._connector_id,
            connector=self._connector,
            server_info=self._server_info or {},
            protocol_version=self._protocol_version or "",
            tls_host_set=self._endpoint.allowlist.hosts,
            tools=tools,
            oauth_metadata_digest=self._oauth_metadata_digest,
            aliases=aliases,
            pinned=pinned,
        )
        # The uncut listing: a snapshot is stored and its descriptions reach a model.
        self._refuse_token_echo([self._server_info, tools])
        return snapshot

    async def health_check(self, pinned: ConnectorSnapshot) -> HealthReport:
        """Handshake, ``tools/list`` and a drift report. No tool is called."""
        live = await self.capture_snapshot(pinned=pinned)
        return HealthReport(detect_drift(pinned, live), live)

    async def call_tool(
        self,
        pinned: ConnectorSnapshot,
        exposed_name: str,
        arguments: dict[str, Any],
        *,
        principal_kind: str,
    ) -> ToolCallResult:
        """Call one approved tool once.

        Everything that can be checked locally is checked before any connection is opened. The
        session is then compared with the snapshot, and the call is refused if this tool or the
        connector has drifted.
        """
        check_principal_kind(principal_kind)
        if pinned.connector_id != self._connector_id:
            raise InvalidRequest("the pinned snapshot belongs to another connector")
        tool = pinned.tool(exposed_name)
        checked = await validate_arguments_bounded(tool.input_schema, arguments)
        self._check_configuration(pinned)
        try:
            await self._verify_session(pinned, exposed_name)
        except BrokerError as error:
            error.request_sent = False  # Only the handshake or the listing was sent.
            raise
        result = await self._exchange(
            "tools/call", {"name": tool.upstream_name, "arguments": checked}, is_call=True
        )
        clean = sanitize_result(
            result,
            connector=pinned.connector,
            tool=tool.exposed_name,
            principal_kind=principal_kind,
            tokens=self._tokens,
        )
        return ToolCallResult(
            payload=clean.payload,
            is_error=clean.is_error,
            truncated=clean.truncated,
            dropped_items=clean.dropped_items,
            upstream_tool_name=tool.upstream_name,
            tool_sha256=tool.tool_sha256,
            tools_changed=self._tools_changed,
        )

    # --- Session -------------------------------------------------------------------------------

    @property
    def _tokens(self) -> tuple[SecretToken, ...]:
        return () if self._token is None else (self._token,)

    def _refuse_token_echo(self, value: Any) -> None:
        # The strings themselves as well: JSON text escapes a quote or backslash in a token.
        for text in (canonical_json(value).decode("utf-8"), "\n".join(_strings(value))):
            scan_for_token_echo(text, self._tokens, request_sent=True)

    def _check_configuration(self, pinned: ConnectorSnapshot) -> None:
        """Drift that is visible without contacting, or giving the token to, the server."""
        changes = []
        if sorted(pinned.tls_host_set) != sorted(self._endpoint.allowlist.hosts):
            changes.append("tls_host_set")
        if pinned.oauth_metadata_digest != self._oauth_metadata_digest:
            changes.append("oauth_metadata_digest")
        if changes:
            raise SnapshotDriftDetected(
                "the connector's configuration differs from its approved snapshot",
                details={"quarantine_connector": True, "connector_changes": changes},
            )

    async def _verify_session(self, pinned: ConnectorSnapshot, exposed_name: str) -> None:
        """Compare the live declarations once per session, and again after a change notice."""
        if self._verified_sha256 == pinned.snapshot_sha256 and not self._tools_changed:
            return
        self._verified_sha256 = None
        drift = (await self.health_check(pinned)).drift
        if drift.blocks(exposed_name):
            raise SnapshotDriftDetected(
                "the server's declarations differ from the approved snapshot; nothing was called",
                details={
                    "quarantine_connector": drift.quarantine_connector,
                    "connector_changes": list(drift.connector_changes),
                    "quarantined_tools": list(drift.quarantined_tools),
                },
            )
        if not drift.has_drift:
            self._verified_sha256 = pinned.snapshot_sha256

    async def _handshake(self) -> None:
        result = await self._exchange(
            "initialize",
            {
                "protocolVersion": LATEST_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        )
        version, info = result.get("protocolVersion"), result.get("serverInfo")
        if not isinstance(version, str) or version not in SUPPORTED_PROTOCOL_VERSIONS:
            raise ProtocolViolation(
                "the server chose an unsupported protocol version", request_sent=True
            )
        if not isinstance(info, dict) or not all(
            isinstance(info.get(key), str) for key in ("name", "version")
        ):
            raise ProtocolViolation("the server gave no valid serverInfo", request_sent=True)
        capabilities = result.get("capabilities")
        if not isinstance(capabilities, dict) or not isinstance(capabilities.get("tools"), dict):
            raise ProtocolViolation("the server offers no tools", request_sent=True)
        # ``instructions`` is not read, so no caller or model can receive it.
        self._protocol_version = version
        await self._exchange("notifications/initialized", None)
        self._server_info = info

    async def _list_tools(self) -> list[Any]:
        tools: list[Any] = []
        cursors: set[str] = set()
        params: dict[str, Any] = {}
        size = 0
        deadline = asyncio.get_running_loop().time() + self._timeout
        for _ in range(MAX_LIST_PAGES):
            result = await self._exchange("tools/list", params, deadline=deadline)
            page = result.get("tools")
            if not isinstance(page, list):
                raise ProtocolViolation("the tool list is malformed", request_sent=True)
            tools += page
            size += len(canonical_json(page))
            if len(tools) > MAX_TOOLS or size > self._max_response_bytes:
                raise ResponseTooLarge("the tool list is too large", request_sent=True)
            cursor = result.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or cursor in cursors:
                raise ProtocolViolation("the tool list has a bad cursor", request_sent=True)
            cursors.add(cursor)
            params = {"cursor": cursor}
        raise ResponseTooLarge("the tool list has too many pages", request_sent=True)

    # --- One HTTP exchange ---------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            # Not compressed, so the byte limit is a limit on what is parsed.
            "Accept-Encoding": "identity",
            "Content-Type": "application/json",
            "User-Agent": CLIENT_INFO["name"],
        }
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token.reveal()}"
        if self._session_id is not None:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol_version is not None:
            headers["MCP-Protocol-Version"] = self._protocol_version
        return headers

    async def _exchange(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        is_call: bool = False,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """POST one message. ``params=None`` sends a notification, which has no answer.

        One deadline covers the whole exchange, so a slow stream cannot extend it.
        """
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        request_id = None
        if params is not None:
            self._next_id += 1
            request_id = self._next_id
            message |= {"id": request_id, "params": params}
        state = SendState()
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + self._timeout
        try:
            async with (
                asyncio.timeout_at(deadline),
                self._http.stream(
                    "POST",
                    self._endpoint.url,
                    content=canonical_json(message),
                    headers=self._headers(),
                    extensions={SEND_STATE: state},
                ) as response,
            ):
                return await self._answer(response, request_id, is_call=is_call)
        except (TimeoutError, httpx.TimeoutException):
            failure = _NoAnswer("the server did not answer in time")
        except httpx.HTTPError:
            failure = _NoAnswer("the connection failed before a complete answer")
        except _NoAnswer as error:
            failure = error
        details = {} if failure.status is None else {"status": failure.status}
        if is_call and state.maybe_sent:
            raise ToolCallUncertain(
                f"{failure.reason}; the tool may have run", request_sent=True, details=details
            ) from None
        raise UpstreamUnavailable(
            failure.reason, request_sent=state.maybe_sent, details=details
        ) from None

    async def _answer(
        self, response: httpx.Response, request_id: int | None, *, is_call: bool
    ) -> dict[str, Any]:
        status = response.status_code
        if 300 <= status < 400:
            # PinnedTransport refuses these itself; this covers any other transport.
            raise RedirectRefused("the server answered with a redirect", request_sent=True)
        if not 200 <= status < 300:
            # A gateway that gives up can still have delivered the call.
            if is_call and (status == 408 or status >= 500):
                raise _NoAnswer("the server gave no definite answer", status)
            raise UpstreamHttpError(
                "the server refused the request", request_sent=True, details={"status": status}
            )
        if request_id is None:
            return {}
        if status != 200:
            raise _NoAnswer("the server sent no answer", status)
        self._read_session_id(response)
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ProtocolViolation("the answer is compressed", request_sent=True)
        kind = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if kind == "application/json":
            body = b"".join([chunk async for chunk in self._bounded(response)])
            found = self._read_message(body, request_id)
            if found is None:
                raise ProtocolViolation("the answer has no result", request_sent=True)
            return found
        if kind != "text/event-stream":
            raise ProtocolViolation("the answer has an unsupported type", request_sent=True)
        async for data in _sse_messages(self._bounded(response)):
            found = self._read_message(data, request_id)
            if found is not None:
                return found
        raise _NoAnswer("the stream ended before the answer")

    def _read_session_id(self, response: httpx.Response) -> None:
        """Only the ``initialize`` answer may set it."""
        value = response.headers.get("mcp-session-id")
        if self._protocol_version is not None or value is None:
            return
        if not _SESSION_ID.fullmatch(value):
            raise ProtocolViolation("the session id is malformed", request_sent=True)
        self._session_id = value

    async def _bounded(self, response: httpx.Response) -> AsyncIterator[bytes]:
        size = 0
        async for chunk in response.aiter_raw():
            size += len(chunk)
            if size > self._max_response_bytes:
                raise ResponseTooLarge("the answer is too large", request_sent=True)
            yield chunk

    def _read_message(self, data: bytes, request_id: int) -> dict[str, Any] | None:
        """The result for ``request_id``, or None for a notification."""
        try:
            message = strict_loads(data)
        except ValueError:
            raise ProtocolViolation("the answer is not valid JSON", request_sent=True) from None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise ProtocolViolation("the answer is not a JSON-RPC message", request_sent=True)
        if "method" in message:
            if "id" in message:
                # Sampling, elicitation, roots, or anything else the client never offered.
                raise ServerRequestRefused(
                    "the server sent a request of its own; the broker answers none",
                    request_sent=True,
                )
            if message["method"] == _TOOLS_CHANGED:
                self._tools_changed = True
            return None
        answered, error = message.get("id"), message.get("error")
        # An error may carry a null id when the server could not read the request.
        if not (type(answered) is int and answered == request_id) and not (
            answered is None and error is not None
        ):
            raise ProtocolViolation("the answer is for another request", request_sent=True)
        if error is not None:
            code = error.get("code") if isinstance(error, dict) else None
            if type(code) is not int:
                raise ProtocolViolation("the error answer is malformed", request_sent=True)
            if code in _UNCERTAIN_RPC_CODES:
                raise _NoAnswer("the server reported a lost or timed-out request")
            raise UpstreamRpcError(
                "the server answered with an error", request_sent=True, details={"rpc_code": code}
            )
        if not isinstance(message.get("result"), dict):
            raise ProtocolViolation("the answer has no result", request_sent=True)
        return message["result"]


__all__ = [
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_TIMEOUT",
    "LATEST_PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "HealthReport",
    "McpBrokerClient",
    "ToolCallResult",
]

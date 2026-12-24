"""Read-only checks of the MCP server: the tools it can register against the manifest, and a
live stdio handshake (initialize, tools/list). No tool is ever called.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import queue
import select
import signal
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .live_check import Report, clean, parse_json

MANIFEST = Path("agent-tools") / "platform-agent-manifest.json"
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
MAX_PAGES = 50
MAX_CURSOR = 4096
INSTALL_HINT = (
    "Install the mcp extra: pip install 'tessera-control[mcp]' (from a checkout: '.[mcp]')."
)
# Seconds close() waits, at most, for each step of ending the server.
EXIT_WAIT, TERM_WAIT, KILL_WAIT, READER_WAIT = 1.0, 1.0, 1.0, 0.5
LIVE_HINT = "Give --token-file, --project-id and --destination, or set the variables named above."
# Fixed texts of tessera_mcp.server, recognized in the captured stderr (which is never printed).
_SCOPES_UNREAD = b"scopes could not be read"
_CONFIG_INVALID = b"configuration/credential reference invalid"

Schemas = dict[str, Any]


@dataclass(frozen=True)
class LiveServer:
    """How to start the server. ``environment`` holds references, never credential values."""

    command: Sequence[str]
    environment: Mapping[str, str]
    timeout: float
    max_bytes: int


def shipped_manifest() -> Path | None:
    """The manifest in this source tree or in the installed share directory."""
    candidates = (
        Path(__file__).resolve().parents[2] / "docs" / MANIFEST,
        Path(sysconfig.get_path("data")) / "share" / "tessera" / "docs" / MANIFEST,
    )
    return next((path for path in candidates if path.is_file()), None)


def manifest_schemas(document: Any) -> Schemas:
    """Tool name to MCP input schema for each tool an MCP server can register."""
    from .tool_registry_platform import PROGRAM_DOCUMENT_MANIFEST

    # Declared as their own module; no MCP server registers them.
    declared_only = {tool["name"] for tool in PROGRAM_DOCUMENT_MANIFEST["tools"]}
    tools = document.get("tools") if isinstance(document, dict) else None
    if not isinstance(tools, list) or not all(isinstance(tool, dict) for tool in tools):
        raise ValueError("not a tool manifest")
    found = {
        tool["mcp_tool"]: tool.get("mcp_input_schema")
        for tool in tools
        if isinstance(tool.get("mcp_tool"), str) and tool["mcp_tool"] not in declared_only
    }
    if not found:
        raise ValueError("no MCP tools")
    return found


def _load_manifest(report: Report, path: Path | None) -> tuple[Schemas, bool] | None:
    """The expected schemas and whether they came from a file, or None (reported)."""
    given = path is not None
    path = path or shipped_manifest()
    if path is None:
        return _build_manifest(report)
    source = "the --manifest file" if given else "the shipped manifest"
    try:
        with path.expanduser().open("rb") as stream:
            content = stream.read(MAX_MANIFEST_BYTES + 1)
        if len(content) > MAX_MANIFEST_BYTES:
            raise ValueError("too large")
        expected = manifest_schemas(parse_json(content))
    except (OSError, ValueError):
        report.fail(
            "mcp.manifest",
            f"{source} cannot be read as a tool manifest",
            "Write one with: tessera mcp manifest --agent-view --out FILE",
        )
        return None
    missing = [name for name, schema in expected.items() if not isinstance(schema, dict)]
    if missing:
        report.fail(
            "mcp.manifest",
            f"{source} has {len(missing)} of {len(expected)} MCP tools without an input schema",
            "It was written without the mcp extra; write it again with the extra installed.",
        )
        return None
    report.passed("mcp.manifest", f"{source}: {len(expected)} MCP tools")
    return expected, True


def _build_manifest(report: Report) -> tuple[Schemas, bool] | None:
    from .store import initialize_state
    from .tool_manifest_cli import build_document

    if importlib.util.find_spec("mcp") is None:
        report.warn(
            "mcp.manifest",
            "not checked: no shipped manifest was found, and building one needs the mcp extra",
            INSTALL_HINT,
        )
        return None
    try:
        with tempfile.TemporaryDirectory() as scratch, warnings.catch_warnings():
            warnings.simplefilter("ignore")
            state = Path(scratch) / "state"
            initialize_state(state)
            expected = manifest_schemas(build_document(state))
    except Exception as error:  # noqa: BLE001 - by class; the text may name local paths
        report.fail(
            "mcp.manifest",
            f"no shipped manifest was found and building one failed ({type(error).__name__})",
            "Give --manifest FILE, or check the installation.",
        )
        return None
    report.warn(
        "mcp.manifest",
        f"no shipped manifest was found; built one from this installation ({len(expected)} MCP "
        "tools)",
        "Give --manifest FILE to compare with a released manifest.",
    )
    return expected, False


def compare(actual: Schemas, expected: Schemas) -> tuple[list[str], list[str], list[str]]:
    """Names that are unknown, that have another input schema, and that are missing."""
    return (
        sorted(actual.keys() - expected.keys()),
        sorted(name for name in actual.keys() & expected.keys() if actual[name] != expected[name]),
        sorted(expected.keys() - actual.keys()),
    )


def registered_tools() -> tuple[Schemas, frozenset[str]]:
    """Every tool this installation can register, and which come from module tool sets."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        from .module_plugins import installed_mcp_declarations
        from .tool_registry import full_mcp_server

        server = full_mcp_server()
        tools = asyncio.run(server.list_tools())
    return {tool.name: tool.inputSchema for tool in tools}, frozenset(
        installed_mcp_declarations(server)
    )


def _check_registry(report: Report, expected: Schemas, from_file: bool) -> Schemas:
    """Compare the registry; returns the module tools a live server may add to the manifest."""
    if importlib.util.find_spec("mcp") is None:
        report.warn("mcp.registry", "not checked: the mcp package is not installed", INSTALL_HINT)
        return {}
    try:
        actual, plugins = registered_tools()
    except ImportError:
        report.warn("mcp.registry", "not checked: the mcp package cannot be imported", INSTALL_HINT)
        return {}
    except Exception as error:  # noqa: BLE001
        report.fail(
            "mcp.registry",
            f"the MCP server's tools cannot be registered ({type(error).__name__})",
            "Check for a mixed installation or an incompatible module tool set.",
        )
        return {}
    extra = {name: actual.pop(name) for name in plugins - expected.keys() if name in actual}
    added = f", plus {len(extra)} from installed module tool sets" if extra else ""
    unknown, changed, missing = compare(actual, expected)
    if unknown or changed or missing:
        report.fail(
            "mcp.registry",
            "this installation's tools differ from the manifest",
            "Compare versions; in a checkout, write the manifest again with tessera mcp manifest.",
            [
                *(f"{name} (not in the manifest)" for name in unknown),
                *(f"{name} (input schema differs)" for name in changed),
                *(f"{name} (not registered)" for name in missing),
            ],
        )
    elif from_file:
        report.passed("mcp.registry", f"{len(actual)} registered tools equal the manifest{added}")
    else:
        report.warn(
            "mcp.registry",
            f"{len(actual)} registered tools{added}; the manifest was built from them, so this "
            "is not an independent comparison",
            "Give --manifest FILE to compare with a released manifest.",
        )
    return extra


class HandshakeError(Exception):
    """A failed handshake; the text is fixed and safe to print."""


class StdioClient:
    """Newline-delimited JSON-RPC to a child process, under one deadline and one output cap."""

    def __init__(self, server: LiveServer, popen: Callable[..., Any] = subprocess.Popen):
        self._deadline = time.monotonic() + server.timeout
        self._timeout, self._max_bytes = server.timeout, server.max_bytes
        self._next_id = 0
        self._lines: queue.Queue[bytes | HandshakeError] = queue.Queue()
        self.stderr = bytearray()
        self._process = popen(
            list(server.command),
            env=dict(server.environment),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # its own group, so close() also ends what it started
        )
        os.set_blocking(self._process.stdin.fileno(), False)  # _send must not outlast the deadline
        self._readers = [
            threading.Thread(target=reader, daemon=True)
            for reader in (self._read_stdout, self._read_stderr)
        ]
        for reader in self._readers:
            reader.start()

    def _read_stdout(self) -> None:
        total, pending = 0, bytearray()
        try:
            while chunk := self._process.stdout.read1(65536):
                total += len(chunk)
                if total > self._max_bytes:
                    self._lines.put(
                        HandshakeError(f"the server wrote more than {self._max_bytes} bytes")
                    )
                    return
                pending += chunk
                if b"\n" in chunk:
                    *lines, rest = pending.split(b"\n")
                    pending = bytearray(rest)
                    for line in lines:
                        self._lines.put(bytes(line))
        except (OSError, ValueError):  # closed under the reader
            pass
        self._lines.put(HandshakeError("the server closed its output before answering"))

    def _read_stderr(self) -> None:
        try:
            while chunk := self._process.stderr.read1(65536):  # drained past the cap, not kept
                self.stderr += chunk[: MAX_STDERR_BYTES - len(self.stderr)]
        except (OSError, ValueError):
            pass

    def _send(self, message: dict[str, Any]) -> None:
        # Straight to the descriptor: nothing is left in a buffer for close() to block on.
        rest = json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n"
        try:
            descriptor = self._process.stdin.fileno()
            writable = select.poll()
            writable.register(descriptor, select.POLLOUT)
            while rest:
                left = self._deadline - time.monotonic()
                if left <= 0 or not writable.poll(left * 1000):
                    raise HandshakeError(
                        f"the server did not read its input within {self._timeout:g}s of starting"
                    )
                try:
                    rest = rest[os.write(descriptor, rest) :]
                except BlockingIOError:  # less room than an atomic write needs
                    time.sleep(0.01)
        except (OSError, ValueError):
            raise HandshakeError("the server stopped reading its input") from None

    def notify(self, method: str) -> None:
        self._send({"method": method})

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        self._send({"id": self._next_id, "method": method, "params": params})
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, self._deadline - time.monotonic()))
            except queue.Empty:
                raise HandshakeError(
                    f"no answer to {method} within {self._timeout:g}s of starting the server"
                ) from None
            if isinstance(line, HandshakeError):
                raise line
            try:
                message = parse_json(line)
            except ValueError:
                message = None
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise HandshakeError("the server wrote something other than JSON-RPC to stdout")
            if "method" in message or message.get("id") != self._next_id:
                continue  # a notification or a server request; neither is needed here
            if isinstance(message.get("error"), dict):
                code = message["error"].get("code")
                shown = code if isinstance(code, int) else "missing"
                raise HandshakeError(f"the server answered {method} with an error (code {shown})")
            if not isinstance(message.get("result"), dict):
                raise HandshakeError(f"the server answered {method} without a result")
            return message["result"]

    def _signal(self, number: int) -> None:
        try:
            os.killpg(self._process.pid, number)
        except (ProcessLookupError, PermissionError):
            pass

    def _wait(self, seconds: float) -> bool:
        try:
            self._process.wait(seconds)
        except subprocess.TimeoutExpired:
            return False
        return True

    def kill(self) -> None:
        """End the server and its group at once, without waiting."""
        self._signal(signal.SIGKILL)

    def close(self) -> None:
        """End the server and anything it started: closed stdin, then SIGTERM, then SIGKILL.
        Takes no longer than the sum of the waits, whatever the server does."""
        try:
            self._process.stdin.close()
        except OSError:
            pass
        if not self._wait(EXIT_WAIT):
            self._signal(signal.SIGTERM)
            self._wait(TERM_WAIT)
        self.kill()
        self._wait(KILL_WAIT)
        deadline = time.monotonic() + READER_WAIT
        for reader in self._readers:
            reader.join(max(0.0, deadline - time.monotonic()))
        for stream, reader in zip(
            (self._process.stdout, self._process.stderr), self._readers, strict=True
        ):
            if not reader.is_alive():  # closing a pipe under a blocked read would block too
                stream.close()


class _EndOnSignal:
    """While active, SIGTERM and SIGHUP also end the server, which is in its own session and
    would otherwise outlive this process. Each signal then has its previous effect. Signals that
    were ignored stay ignored; off the main thread, where Python allows no handlers, this does
    nothing."""

    def __init__(self) -> None:
        self._previous: dict[int, Any] = {}
        self._client: StdioClient | None = None
        self._pending: int | None = None

    def __enter__(self) -> _EndOnSignal:
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGTERM, signal.SIGHUP):
                previous = signal.getsignal(number)
                # None is a handler that Python did not install and could not put back.
                if previous is not None and previous != signal.SIG_IGN:
                    self._previous[number] = previous
                    signal.signal(number, self._handle)
        return self

    def __exit__(self, *_: object) -> None:
        self._restore()
        self._deliver()

    def watch(self, client: StdioClient) -> None:
        """The server is running; act on a signal that arrived while it was being started."""
        self._client = client
        if self._pending is not None:
            client.kill()
            self._restore()
            self._deliver()

    def _handle(self, number: int, _: object) -> None:
        self._pending = number
        if self._client is not None:
            self._client.kill()
            self._restore()
            self._deliver()

    def _restore(self) -> None:
        while self._previous:
            number, previous = self._previous.popitem()
            signal.signal(number, previous)

    def _deliver(self) -> None:
        number, self._pending = self._pending, None
        if number is not None:
            signal.raise_signal(number)


def _list_tools(client: StdioClient) -> Schemas:
    tools: Schemas = {}
    params: dict[str, Any] = {}
    for _ in range(MAX_PAGES):
        page = client.request("tools/list", params)
        listed = page.get("tools")
        if not isinstance(listed, list):
            raise HandshakeError("the server's tools/list answer has no tool list")
        for tool in listed:
            name = tool.get("name") if isinstance(tool, dict) else None
            if not isinstance(name, str) or name in tools:
                raise HandshakeError("the server listed a tool without a name or listed one twice")
            tools[name] = tool.get("inputSchema")
        cursor = page.get("nextCursor")
        if cursor is None:
            return tools
        if not isinstance(cursor, str) or len(cursor) > MAX_CURSOR:  # it is sent back
            raise HandshakeError(
                f"the server's nextCursor is not a string of at most {MAX_CURSOR} characters"
            )
        params = {"cursor": cursor}
    raise HandshakeError(f"the server's tool list did not end within {MAX_PAGES} pages")


def _failure_hint(stderr: bytes) -> str:
    if _CONFIG_INVALID in stderr:
        return "Check the control URL, token file (owner-only), project id and destination."
    if b"No module named" in stderr:
        return INSTALL_HINT
    size = f"{len(stderr)} bytes on stderr, not shown" if stderr else "nothing on stderr"
    return (
        f"The server wrote {size}. Run it by hand to see its log, or allow more time "
        "(--mcp-timeout)."
    )


def _check_live(
    report: Report, server: LiveServer, expected: Schemas, popen: Callable[..., Any]
) -> None:
    with _EndOnSignal() as guard:
        _check_handshake(report, server, expected, popen, guard)


def _check_handshake(
    report: Report,
    server: LiveServer,
    expected: Schemas,
    popen: Callable[..., Any],
    guard: _EndOnSignal,
) -> None:
    from tessera_mcp import PROTOCOL_VERSION

    try:
        client = StdioClient(server, popen)
    except (OSError, ValueError) as error:
        report.fail(
            "mcp.live.initialize",
            f"the MCP server could not be started ({type(error).__name__})",
            "Check --server-command: a program on PATH and its arguments; no shell is used.",
        )
        return
    stage, started, tools, failure = "mcp.live.initialize", {}, {}, None
    try:
        guard.watch(client)
        started = client.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "tessera-check", "version": "1"},
            },
        )
        if started.get("protocolVersion") == PROTOCOL_VERSION:
            client.notify("notifications/initialized")
            stage = "mcp.live.tools"
            tools = _list_tools(client)
    except HandshakeError as error:
        failure = str(error)
    finally:
        client.close()
    stderr = bytes(client.stderr)
    if stage == "mcp.live.tools":
        report.passed("mcp.live.initialize", f"initialized with protocol {PROTOCOL_VERSION}")
    if failure is not None:
        report.fail(stage, failure, _failure_hint(stderr))
        return
    if stage == "mcp.live.initialize":
        report.fail(
            stage,
            f"the server speaks protocol {clean(started.get('protocolVersion'))}, not "
            f"{PROTOCOL_VERSION}",
            "Run the MCP server from the same Tessera version as this command.",
        )
        return
    if _SCOPES_UNREAD in stderr:
        report.fail(
            "mcp.live.scopes",
            "the server could not read the credential's scopes from the control API",
            "Check the control URL, credential, project and destination (tessera api check).",
        )
    _report_live_tools(report, tools, expected)


def _report_live_tools(report: Report, tools: Schemas, expected: Schemas) -> None:
    unknown, changed, missing = compare(tools, expected)
    if not tools:
        report.fail(
            "mcp.live.tools",
            "the server lists no tools",
            "Check --server-command; a Tessera MCP server always has its status tool.",
        )
        return
    if unknown or changed:
        report.fail(
            "mcp.live.tools",
            f"{len(unknown) + len(changed)} of {len(tools)} live tools differ from the manifest",
            "The server and the manifest are from different versions; update the older one.",
            [
                *(f"{name} (not in the manifest)" for name in unknown),
                *(f"{name} (input schema differs)" for name in changed),
            ],
        )
    else:
        report.passed("mcp.live.tools", f"{len(tools)} live tools, each equal to the manifest")
    if missing:
        report.warn(
            "mcp.live.optional",
            f"{len(missing)} manifest tools are not offered by this server",
            "Expected unless you need one: the credential's scopes and the server's switches "
            "decide which tools it offers.",
            missing,
        )


def check_mcp(
    report: Report,
    *,
    manifest: Path | None,
    server: LiveServer | None,
    not_live: str,
    popen: Callable[..., Any] = subprocess.Popen,
) -> None:
    """Registry parity, then the live handshake; ``not_live`` says why ``server`` is None (empty
    when that is already reported)."""
    loaded = _load_manifest(report, manifest)
    if loaded is None:
        if server is not None:
            report.warn(
                "mcp.live", "not checked: no manifest to compare with", "Fix mcp.manifest first."
            )
    else:
        expected, from_file = loaded
        plugins = _check_registry(report, expected, from_file)
        if server is not None:
            if importlib.util.find_spec("mcp") is None and server.command[0] == sys.executable:
                report.fail(
                    "mcp.live", "the MCP server needs the mcp package, not installed", INSTALL_HINT
                )
            else:
                _check_live(report, server, {**expected, **plugins}, popen)
    if server is None and not_live:
        if not_live.startswith("no value"):
            hint = LIVE_HINT
        elif not_live.startswith("--offline"):
            hint = "Run without --offline to try the handshake."
        else:
            hint = "Resolve that and run it again."
        report.warn(
            "mcp.live",
            f"not checked: {not_live}",
            hint,
        )

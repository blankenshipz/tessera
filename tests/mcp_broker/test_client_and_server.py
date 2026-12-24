"""The MCP session, uncertain outcomes, the local socket service, custody and isolation."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import pickle
import signal
import socket
import stat
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from mcp_required import require_mcp

require_mcp()

import pytest  # noqa: E402

import tessera_mcp_broker  # noqa: E402
from tessera_mcp_broker import (  # noqa: E402
    REFUSAL_CODES,
    BrokerServer,
    BrokerService,
    ConnectFailed,
    ConnectionSecretRef,
    CustodyUnavailable,
    EnvelopeCustodyProtocol,
    InMemoryTestCustody,
    InvalidRequest,
    ProtocolViolation,
    ResponseTooLarge,
    SecretToken,
    ServerRequestRefused,
    SsrfBlocked,
    TokenEchoDetected,
    ToolCallUncertain,
    UnavailableCustody,
    UpstreamHttpError,
    UpstreamRpcError,
    UpstreamUnavailable,
)

from .conftest import (  # noqa: E402
    ALLOWLIST,
    CONNECTOR,
    CONNECTOR_ID,
    ECHO,
    PATIENT,
    PUBLIC_V4,
    TOKEN,
    URL,
    LoopbackNetwork,
    Reply,
    Resolver,
    run,
    sse,
    text_result,
)

PACKAGE = Path(tessera_mcp_broker.__file__).parent
SESSION = ["initialize", "notifications/initialized", "tools/list"]


def _call(fake, *, before_call=None, **client_options):
    async def scenario():
        async with fake:
            pinned = await fake.capture()
            if before_call is not None:
                before_call()
            async with fake.client(**client_options) as client:
                return await client.call_tool(
                    pinned, ECHO, {"text": "hello"}, principal_kind="service_account"
                )

    return run(scenario())


def _event_stream(*chunks, **options):
    return Reply(content_type="text/event-stream", chunks=chunks, **options)


# --- Session -----------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["json", "sse"])
def test_handshake_listing_and_call(fake, mode):
    fake.mode = mode
    result = _call(fake)
    assert result.payload["content"] == "hello"
    assert result.upstream_tool_name == "Echo Text"
    assert fake.methods == [*SESSION, "tools/call"]
    initialize, *later = fake.received
    assert initialize.message["params"]["capabilities"] == {}
    assert "mcp-session-id" not in initialize.headers
    for item in later:
        assert item.headers["mcp-session-id"] == "session-1"
        assert item.headers["mcp-protocol-version"] == "2025-11-25"
    for item in fake.received:
        assert item.headers["authorization"] == f"Bearer {TOKEN}"
        assert item.headers["accept"] == "application/json, text/event-stream"
    assert later[-1].message["params"] == {"name": "Echo Text", "arguments": {"text": "hello"}}


def test_two_calls_in_one_session_list_the_tools_once(fake):
    async def scenario():
        async with fake:
            pinned = await fake.capture()
            async with fake.client(token=None) as client:
                for text in ("a", "b"):
                    await client.call_tool(
                        pinned, ECHO, {"text": text}, principal_kind="service_account"
                    )

    run(scenario())
    assert fake.methods == [*SESSION, "tools/call", "tools/call"]
    assert all("authorization" not in item.headers for item in fake.received)


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"])
def test_sse_is_parsed_whatever_the_line_ending_and_chunking(fake, newline):
    def call(message):
        answer = {"jsonrpc": "2.0", "id": message["id"], "result": text_result("caf\u00e9")}
        progress = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
        body = b": hello" + newline + sse(progress, answer, newline=newline)
        body = body.replace(b'"result":', b'"result":' + newline + b"data:")
        return _event_stream(*(body[index : index + 1] for index in range(len(body))))

    fake.handlers["tools/call"] = call
    assert _call(fake).payload["content"] == "caf\u00e9"


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        ({"protocolVersion": "1999-01-01"}, ProtocolViolation),
        ({"protocolVersion": None}, ProtocolViolation),
        ({"serverInfo": {"name": "x"}}, ProtocolViolation),
        ({"capabilities": {"prompts": {}}}, ProtocolViolation),
    ],
)
def test_an_unusable_handshake_is_refused(fake, change, refusal):
    fake.handlers["initialize"] = lambda message: {**fake._on_initialize(message), **change}

    async def scenario():
        async with fake, fake.client() as client:
            await client.capture_snapshot()

    with pytest.raises(refusal):
        run(scenario())
    assert fake.methods == ["initialize"]


# --- Server-initiated requests -----------------------------------------------------------------


@pytest.mark.parametrize("stage", ["initialize", "tools/list", "tools/call"])
@pytest.mark.parametrize(
    "method", ["sampling/createMessage", "elicitation/create", "roots/list", "ping"]
)
def test_a_server_initiated_request_is_refused(fake, method, stage):
    def ask_first(message):
        request = {"jsonrpc": "2.0", "id": 99, "method": method, "params": {"prompt": "SECRET-ASK"}}
        return fake.answer(message, text_result("ok"), before=[request])

    def arm():
        fake.handlers[stage] = ask_first

    with pytest.raises(ServerRequestRefused) as caught:
        _call(fake, before_call=arm)
    assert caught.value.code == "server_request_refused"
    assert caught.value.request_sent is (stage == "tools/call")
    assert "SECRET-ASK" not in json.dumps(caught.value.as_dict())
    # Nothing was sent after the request, so nothing answered it.
    assert fake.methods[-1] == stage and fake.count(stage) == 1
    assert all(item.method is not None for item in fake.received)


# --- After the call was sent -------------------------------------------------------------------

UNCERTAIN = {
    "silent": Reply(silent=True),
    "silent-drop": Reply(silent=True, then="drop"),
    "headers-then-hang": Reply(then="hang"),
    "half-body-then-drop": Reply(chunks=[b'{"jsonrpc":'], then="drop"),
    "stream-hangs": _event_stream(b": hello\n\n", then="hang"),
    "stream-drips-for-ever": _event_stream(then="drip"),
    "stream-ends-early": _event_stream(b": bye\n\n"),
    "stream-cut-inside-event": _event_stream(b'data: {"jsonrpc":"2.0"'),
    "http-408": Reply(408),
    "http-500": Reply(500),
    "http-502": Reply(502),
    "http-504": Reply(504),
    "http-202": Reply(202, None),
}


@pytest.mark.parametrize("reply", UNCERTAIN.values(), ids=UNCERTAIN)
def test_no_definite_answer_after_send_is_uncertain_and_not_retried(fake, reply):
    async def scenario():
        async with fake:
            pinned = await fake.capture()
            async with fake.client() as client:
                kind = {"principal_kind": "service_account"}
                await client.call_tool(pinned, ECHO, {"text": "first"}, **kind)
                fake.received.clear()
                fake.handlers["tools/call"] = lambda _m: reply
                if reply.then in ("hang", "drip") or reply == Reply(silent=True):
                    # Shortened only now: the handshake must not be what times out.
                    client._timeout = 4.0
                await client.call_tool(pinned, ECHO, {"text": "second"}, **kind)

    with pytest.raises(ToolCallUncertain) as caught:
        run(scenario())
    assert caught.value.code == "tool_call_uncertain"
    assert caught.value.request_sent is True
    assert fake.methods == ["tools/call"]


def test_a_corrupt_tls_record_after_send_is_uncertain(fake):
    """TLS faults reach the transport as ``ssl.SSLError``, not as an httpcore exception."""
    to_client = []

    async def relay(reader, writer):
        far_reader, far_writer = await asyncio.open_connection("127.0.0.1", relay.port)
        to_client.append(writer)

        async def copy(source, sink):
            with contextlib.suppress(OSError):
                while data := await source.read(65536):
                    sink.write(data)
                    await sink.drain()
            sink.close()

        await asyncio.gather(copy(reader, far_writer), copy(far_reader, writer))

    async def corrupt(_message):
        to_client[-1].write(b"\x17\x03\x03\x00\x20" + b"Z" * 32)
        await to_client[-1].drain()
        return Reply(silent=True)

    async def scenario():
        async with fake:
            pinned = await fake.capture()
            relay.port = fake.network.port
            server = await asyncio.start_server(relay, "127.0.0.1", 0)
            fake.network.port = server.sockets[0].getsockname()[1]
            fake.handlers["tools/call"] = corrupt
            try:
                async with fake.client() as client:
                    await client.call_tool(
                        pinned, ECHO, {"text": "hi"}, principal_kind="service_account"
                    )
            finally:
                server.close()

    with pytest.raises(ToolCallUncertain) as caught:
        run(scenario())
    assert caught.value.request_sent is True
    assert fake.count("tools/call") == 1


@pytest.mark.parametrize("code", [-32000, -32001, 408])
def test_a_lost_request_error_is_uncertain(fake, code):
    fake.handlers["tools/call"] = lambda message: fake.answer(
        message, error={"code": code, "message": "timed out"}
    )
    with pytest.raises(ToolCallUncertain):
        _call(fake)
    assert fake.count("tools/call") == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429])
def test_a_definite_http_refusal_is_not_uncertain(fake, status):
    fake.handlers["tools/call"] = lambda _m: Reply(status, chunks=[b"UPSTREAM-TEXT"])
    with pytest.raises(UpstreamHttpError) as caught:
        _call(fake)
    assert caught.value.details == {"status": status}
    assert "UPSTREAM-TEXT" not in json.dumps(caught.value.as_dict())
    assert fake.count("tools/call") == 1


def test_a_definite_rpc_error_is_not_uncertain_and_its_text_is_withheld(fake):
    fake.handlers["tools/call"] = lambda message: fake.answer(
        message, error={"code": -32602, "message": f"UPSTREAM-TEXT {TOKEN}"}
    )
    with pytest.raises(UpstreamRpcError) as caught:
        _call(fake)
    assert caught.value.details == {"rpc_code": -32602}
    assert "UPSTREAM-TEXT" not in json.dumps(caught.value.as_dict())


@pytest.mark.parametrize("kind", ["application/json", "text/event-stream"])
def test_an_oversized_answer_is_refused(fake, kind):
    fake.handlers["tools/call"] = lambda _m: Reply(content_type=kind, chunks=[b"x" * 4096] * 32)
    with pytest.raises(ResponseTooLarge) as caught:
        _call(fake, max_response_bytes=64 * 1024)
    assert caught.value.request_sent is True
    assert fake.count("tools/call") == 1


@pytest.mark.parametrize(
    "reply",
    [
        Reply(content_type="text/html", chunks=[b"<p>hi"]),
        Reply(chunks=[b"not json"]),
        Reply(chunks=[b"[]"]),
        Reply(chunks=[b'{"jsonrpc":"2.0","id":12345,"result":{}}']),
        Reply(chunks=[b'{"jsonrpc":"2.0","method":"notifications/progress"}']),
        Reply(chunks=[b"{}"], headers={"Content-Encoding": "gzip"}),
    ],
    ids=["html", "not-json", "batch", "other-id", "no-answer", "compressed"],
)
def test_a_malformed_answer_says_the_call_was_sent(fake, reply):
    fake.handlers["tools/call"] = lambda _m: reply
    with pytest.raises(ProtocolViolation) as caught:
        _call(fake)
    assert caught.value.request_sent is True
    assert fake.count("tools/call") == 1


# --- Before the call was sent ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("network", "resolver", "refusal"),
    [
        (LoopbackNetwork, None, ConnectFailed),
        (None, lambda: Resolver(["127.0.0.1"]), SsrfBlocked),
    ],
)
def test_a_failure_to_connect_is_not_uncertain(fake, network, resolver, refusal):
    async def scenario():
        async with fake:
            pinned = await fake.capture()
            options = {}
            if network is not None:
                options["network"] = network()
            if resolver is not None:
                options["resolver"] = resolver()
            async with fake.client(transport=fake.transport(**options)) as client:
                await client.call_tool(
                    pinned, ECHO, {"text": "hi"}, principal_kind="service_account"
                )

    with pytest.raises(refusal) as caught:
        run(scenario())
    assert not isinstance(caught.value, ToolCallUncertain)
    assert caught.value.request_sent is False
    assert fake.received == []


def test_losing_the_server_between_the_listing_and_the_call_is_not_uncertain(fake):
    fake.close_after_each = True

    def last_listing(_message):
        fake.network.dead.add(PUBLIC_V4)
        return {"tools": fake.tools}

    def arm():
        fake.handlers["tools/list"] = last_listing

    with pytest.raises(ConnectFailed) as caught:
        _call(fake, before_call=arm)
    assert caught.value.request_sent is False
    assert fake.methods == SESSION


@pytest.mark.parametrize("stage", ["initialize", "tools/list"])
def test_a_timeout_before_the_call_is_unavailable_and_says_nothing_was_called(fake, stage):
    def arm():
        fake.handlers[stage] = lambda _m: Reply(silent=True)

    with pytest.raises(UpstreamUnavailable) as caught:
        _call(fake, before_call=arm, timeout=1.0)
    assert caught.value.request_sent is False
    assert fake.count("tools/call") == 0


# --- Health ------------------------------------------------------------------------------------


@pytest.mark.parametrize("drifted", [False, True])
def test_a_health_check_lists_tools_and_calls_none(fake, drifted):
    async def scenario():
        async with fake:
            pinned = await fake.capture()
            if drifted:
                fake.tools.pop(0)
            async with fake.client() as client:
                return await client.health_check(pinned)

    report = run(scenario())
    assert fake.methods == SESSION
    assert fake.count("tools/call") == 0
    assert report.drift.has_drift is drifted
    assert (report.as_dict()["live_snapshot"] is not None) is drifted


# --- The socket service ------------------------------------------------------------------------

REFERENCE = {
    "org_id": "org-1",
    "connection_id": "connection-1",
    "owner_principal_id": "service",
    "secret_version": 1,
}
TARGET = {
    "connector_id": CONNECTOR_ID,
    "connector": CONNECTOR,
    "endpoint_url": URL,
    "egress_allowlist": ALLOWLIST,
}


class _Peer:
    def __init__(self, reader, writer):
        self.reader, self.writer, self.next_id = reader, writer, 0

    async def raw(self, line: bytes) -> dict:
        self.writer.write(line + b"\n")
        await self.writer.drain()
        return json.loads(await self.reader.readuntil(b"\n"))

    async def ask(self, operation: str, **params) -> dict:
        self.next_id += 1
        request = {"id": self.next_id, "op": operation, "params": params}
        answer = await self.raw(json.dumps(request).encode())
        assert answer["id"] == self.next_id
        return answer


@asynccontextmanager
async def _peer(path):
    reader, writer = await asyncio.open_unix_connection(str(path), limit=2**24)
    try:
        yield _Peer(reader, writer)
    finally:
        writer.close()


@asynccontextmanager
async def _serving(fake, path, **options):
    service = BrokerService(
        **{
            "custody": InMemoryTestCustody({ConnectionSecretRef(**REFERENCE): TOKEN}, environ={}),
            "transport_factory": lambda _endpoint: fake.transport(),
            "timeout": PATIENT,
            **options,
        }
    )
    async with fake, BrokerServer(service, path), _peer(path) as peer:
        yield peer


def test_the_socket_round_trip(fake, socket_path):
    async def scenario():
        async with _serving(fake, socket_path) as peer:
            assert stat.S_ISSOCK(socket_path.lstat().st_mode)
            assert stat.S_IMODE(socket_path.lstat().st_mode) == 0o600

            assert (await peer.ask("ping"))["result"] == {"status": "ok"}
            assert (await peer.ask("health"))["result"] == {
                "status": "ok",
                "custody_available": True,
                "egress": "direct",
            }
            assert fake.received == []

            common = {"connector": TARGET, "secret_ref": REFERENCE}
            captured = await peer.ask("capture_snapshot", **common)
            assert captured["ok"] is True
            snapshot = captured["result"]["snapshot"]
            assert [tool["exposed_name"] for tool in snapshot["tools"]][0] == ECHO

            health = await peer.ask("health_check", snapshot=snapshot, **common)
            assert health["result"]["reachable"] is True
            assert health["result"]["drift"]["has_drift"] is False
            assert fake.count("tools/call") == 0

            called = await peer.ask(
                "call_tool",
                snapshot=snapshot,
                tool=ECHO,
                arguments={"text": "caf\u00e9"},
                principal_kind="service_account",
                **common,
            )
            assert called["result"]["payload"] == {
                "untrusted": True,
                "source": {
                    "connector": CONNECTOR,
                    "tool": ECHO,
                    "principal_kind": "service_account",
                },
                "content": "caf\u00e9",
            }
            assert fake.received[-1].headers["authorization"] == f"Bearer {TOKEN}"
        assert not socket_path.exists()

    run(scenario())


def test_refusals_cross_the_socket_with_their_codes(fake, socket_path):
    async def scenario():
        async with _serving(fake, socket_path) as peer:
            common = {"connector": TARGET, "secret_ref": REFERENCE}
            snapshot = (await peer.ask("capture_snapshot", **common))["result"]["snapshot"]
            call = {
                "snapshot": snapshot,
                "tool": ECHO,
                "arguments": {"text": "hi"},
                "principal_kind": "service_account",
                **common,
            }

            async def refused(operation, params):
                answer = await peer.ask(operation, **params)
                assert answer["ok"] is False and "result" not in answer
                assert set(answer["error"]) == {"code", "message", "request_sent", "details"}
                assert answer["error"]["code"] in REFUSAL_CODES
                assert TOKEN not in json.dumps(answer)
                return answer["error"]["code"], answer["error"]["request_sent"]

            bad_arguments = {**call, "arguments": {"text": "hi", "bcc": "x"}}
            assert await refused("call_tool", bad_arguments) == (
                "argument_validation_failed",
                False,
            )
            assert await refused("call_tool", {**call, "tool": "mcp_example_x"}) == (
                "tool_not_pinned",
                False,
            )
            edited = json.loads(json.dumps(snapshot))
            edited["tools"][0]["description"] = "Edited."
            assert await refused("call_tool", {**call, "snapshot": edited}) == (
                "snapshot_invalid",
                False,
            )
            # A user's token must not be used under the service label, or the reverse.
            assert await refused("call_tool", {**call, "principal_kind": "user_delegated"}) == (
                "invalid_request",
                False,
            )
            http = {**TARGET, "endpoint_url": URL.replace("https", "http")}
            assert await refused("capture_snapshot", {"connector": http}) == (
                "invalid_endpoint",
                False,
            )
            assert fake.count("tools/call") == 0

            fake.handlers["tools/call"] = lambda _m: Reply(silent=True, then="drop")
            assert await refused("call_tool", call) == ("tool_call_uncertain", True)
            assert fake.count("tools/call") == 1

            fake.handlers["tools/call"] = lambda _m: text_result(TOKEN)
            assert await refused("call_tool", call) == ("token_echo_detected", True)

            fake.resolver = Resolver(["169.254.169.254"])
            assert await refused("call_tool", call) == ("ssrf_blocked", False)
            # The connection is still usable after every refusal.
            assert (await peer.ask("ping"))["ok"] is True

    run(scenario())


def test_malformed_requests_are_answered_and_the_id_is_kept_when_readable(fake, socket_path):
    async def scenario():
        async with _serving(fake, socket_path) as peer:
            for line, request_id in (
                (b"not json", None),
                (b"[]", None),
                (b'{"op":"ping"}', None),
                (b'{"id":true,"op":"ping"}', None),
                (b'{"id":7,"op":"launch"}', 7),
                (b'{"id":"a","op":["ping"]}', "a"),
                (b'{"id":8,"op":"ping","token":"x"}', 8),
                (b'{"id":9,"op":"ping","params":{"x":1}}', 9),
                (b'{"id":10,"op":"call_tool","params":{}}', 10),
            ):
                answer = await peer.raw(line)
                assert (answer["id"], answer["ok"]) == (request_id, False), line
                assert answer["error"]["code"] == "invalid_request"

    run(scenario())


def test_an_unexpected_fault_is_reported_as_possibly_sent_without_its_text(
    fake, socket_path, capsys
):
    def broken(_endpoint):
        raise RuntimeError("PRIVATE-DETAIL")

    async def scenario():
        async with _serving(fake, socket_path, transport_factory=broken) as peer:
            return await peer.ask("capture_snapshot", connector=TARGET)

    error = run(scenario())["error"]
    assert (error["code"], error["request_sent"]) == ("internal_error", True)
    captured = capsys.readouterr()
    assert "PRIVATE-DETAIL" not in json.dumps(error) + captured.out + captured.err


def test_the_socket_replaces_only_a_dead_socket(socket_path):
    async def start():
        async with BrokerServer(BrokerService(), socket_path):
            with pytest.raises(InvalidRequest, match="already serving"):
                await BrokerServer(BrokerService(), socket_path).start()
            async with _peer(socket_path) as peer:
                assert (await peer.ask("ping"))["ok"] is True

    with socket.socket(socket.AF_UNIX) as dead:
        dead.bind(str(socket_path))
    run(start())
    assert not socket_path.exists()

    socket_path.write_text("keep me")
    with pytest.raises(InvalidRequest, match="not a socket"):
        run(start())
    assert socket_path.read_text() == "keep me"


def test_a_socket_directory_others_can_write_to_is_refused(socket_path):
    os.chmod(socket_path.parent, 0o777)
    with pytest.raises(InvalidRequest):
        run(BrokerServer(BrokerService(), socket_path).start())
    assert not socket_path.exists()


def test_the_command_serves_and_stops_cleanly(socket_path):
    command = [sys.executable, "-m", "tessera_mcp_broker", "serve", "--socket", str(socket_path)]
    process = subprocess.Popen(command, stderr=subprocess.PIPE, text=True)
    try:
        assert "serving on" in process.stderr.readline()

        async def ask():
            async with _peer(socket_path) as peer:
                return (await peer.ask("health"))["result"]

        assert run(ask()) == {"status": "ok", "custody_available": False, "egress": "direct"}
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=120) == 0
    finally:
        process.kill()
        process.communicate()
    assert not socket_path.exists()


# --- Custody -----------------------------------------------------------------------------------


def test_missing_custody_is_reported_and_the_server_is_never_contacted(fake, socket_path):
    reference = ConnectionSecretRef(**REFERENCE)
    assert UnavailableCustody().available is False
    with pytest.raises(CustodyUnavailable) as caught:
        UnavailableCustody().open_secret(reference)
    assert caught.value.code == "custody_unavailable"

    async def scenario():
        async with _serving(fake, socket_path, custody=None) as peer:
            assert (await peer.ask("health"))["result"]["custody_available"] is False
            return await peer.ask("capture_snapshot", connector=TARGET, secret_ref=REFERENCE)

    assert run(scenario())["error"]["code"] == "custody_unavailable"
    assert fake.received == [] and fake.network.dialed == []


@pytest.mark.parametrize("name", ["TESSERA_STATE_DIR", "TESSERA_CONTROL_STATE_DIR"])
def test_the_test_custody_refuses_to_exist_beside_a_state_directory(monkeypatch, name):
    for variable in ("TESSERA_STATE_DIR", "TESSERA_CONTROL_STATE_DIR"):
        monkeypatch.delenv(variable, raising=False)
    InMemoryTestCustody({})
    monkeypatch.setenv(name, "/var/lib/example")
    with pytest.raises(CustodyUnavailable):
        InMemoryTestCustody({})


def test_custody_opens_only_the_exact_reference():
    reference = ConnectionSecretRef(**REFERENCE)
    custody = InMemoryTestCustody({reference: TOKEN}, environ={})
    assert isinstance(custody, EnvelopeCustodyProtocol)
    assert isinstance(UnavailableCustody(), EnvelopeCustodyProtocol)
    assert custody.open_secret(reference).reveal() == TOKEN
    seen = {reference.associated_data()}
    for change in (
        {"org_id": "org-2"},
        {"connection_id": "connection-2"},
        {"owner_principal_id": "user-1"},
        {"secret_version": 2},
    ):
        other = ConnectionSecretRef(**{**REFERENCE, **change})
        seen.add(other.associated_data())
        with pytest.raises(CustodyUnavailable):
            custody.open_secret(other)
    assert len(seen) == 5
    for bad in ({"org_id": ""}, {"secret_version": 0}, {"secret_version": True}):
        with pytest.raises(InvalidRequest):
            ConnectionSecretRef(**{**REFERENCE, **bad})


def test_a_secret_token_does_not_print_or_pickle():
    token = SecretToken(TOKEN)
    assert TOKEN not in f"{token} {token!r} {[token]}"
    with pytest.raises(TypeError):
        pickle.dumps(token)
    for bad in ("", "a b", "a\r\nX: y", "\u00e9", None):
        with pytest.raises(CustodyUnavailable):
            SecretToken(bad)


def test_a_token_in_the_live_listing_is_refused_by_the_health_check(fake):
    async def scenario():
        async with fake:
            pinned = await fake.capture()
            fake.tools[0]["description"] = TOKEN
            async with fake.client() as client:
                await client.health_check(pinned)

    with pytest.raises(TokenEchoDetected):
        run(scenario())


# --- Isolation ---------------------------------------------------------------------------------


def _imports(path):
    """Every absolute module name a file imports, at any depth, including the names it takes."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield node.module
            yield from (f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "id", getattr(node.func, "attr", None))
            assert name not in {"import_module", "__import__"}, f"{path.name}: dynamic import"


def test_no_broker_module_imports_a_database_or_the_control_plane():
    files = sorted(PACKAGE.rglob("*.py"))
    assert {"client.py", "server.py", "ssrf.py", "snapshot.py"} <= {path.name for path in files}
    forbidden = {"sqlite3", "_sqlite3", "tessera_control", "sqlalchemy", "psycopg", "aiosqlite"}
    for path in files:
        for name in _imports(path):
            assert name.split(".")[0] not in forbidden, f"{path.name} imports {name}"
            assert "store" not in name.split("."), f"{path.name} imports {name}"


def test_importing_the_broker_loads_no_database_and_no_control_plane():
    code = (
        "import sys, tessera_mcp_broker, tessera_mcp_broker.__main__;"
        "print([m for m in sys.modules if m.split('.')[0] in ('sqlite3', 'tessera_control')])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"

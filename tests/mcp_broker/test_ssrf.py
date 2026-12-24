"""Endpoint registration checks, address checks, pinning and redirects."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

from mcp_required import require_mcp

require_mcp()

import httpcore  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

import tessera_mcp_broker  # noqa: E402
from tessera_mcp_broker import (  # noqa: E402
    AllowlistEntry,
    ConnectFailed,
    ConnectorEndpoint,
    EgressAllowlist,
    EgressDenied,
    EndpointNotAllowlisted,
    InvalidEndpoint,
    LocalProxy,
    PinnedTransport,
    RedirectRefused,
    ResolveFailed,
    SsrfBlocked,
    UpstreamUnavailable,
    allowlist_sha256,
    is_connectable_address,
    resolve_public,
    ssrf,
)
from tessera_worker import egress_proxy  # noqa: E402

from .conftest import (  # noqa: E402
    ALLOWLIST,
    ECHO,
    HOST,
    PUBLIC_V4,
    PUBLIC_V6,
    URL,
    LoopbackNetwork,
    Reply,
    Resolver,
    run,
)

BLOCKED = {
    "loopback": "127.0.0.1",
    "loopback-end": "127.255.255.254",
    "rfc1918-10": "10.0.0.1",
    "rfc1918-172": "172.16.0.1",
    "rfc1918-172-end": "172.31.255.254",
    "rfc1918-192": "192.168.1.1",
    "metadata": "169.254.169.254",
    "link-local": "169.254.0.1",
    "cgnat": "100.64.0.1",
    "cgnat-end": "100.127.255.254",
    "this-network": "0.0.0.1",
    "unspecified": "0.0.0.0",
    "broadcast": "255.255.255.255",
    "multicast": "224.0.0.1",
    "multicast-global": "233.252.0.1",
    "v6-loopback": "::1",
    "v6-unspecified": "::",
    "v6-ula-fc": "fc00::1",
    "v6-ula-fd": "fd00::1",
    "v6-link-local": "fe80::1",
    "v6-link-local-zone": "fe80::1%eth0",
    "v6-site-local": "fec0::1",
    "v6-multicast": "ff0e::1",
    "mapped-loopback": "::ffff:127.0.0.1",
    "mapped-private": "::ffff:10.0.0.1",
    "mapped-metadata": "::ffff:169.254.169.254",
    "mapped-hex": "::ffff:7f00:1",
    "mapped-public": f"::ffff:{PUBLIC_V4}",
    "nat64-loopback": "64:ff9b::127.0.0.1",
    "nat64-private": "64:ff9b::10.0.0.1",
    "nat64-metadata": "64:ff9b::169.254.169.254",
    "nat64-public": f"64:ff9b::{PUBLIC_V4}",
    "nat64-local": "64:ff9b:1::1",
    "6to4-loopback": "2002:7f00:1::1",
    "6to4-private": "2002:a00:1::1",
    "6to4-metadata": "2002:a9fe:a9fe::1",
    "6to4-public": "2002:5db8:d822::1",
    "teredo": "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    "not-an-address": "metadata.example.com",
}


async def _get(transport: httpx.AsyncBaseTransport, url: str = URL) -> httpx.Response:
    async with httpx.AsyncClient(transport=transport, trust_env=False) as http:
        return await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})


# --- The shared predicate ----------------------------------------------------------------------


def test_the_public_address_predicate_is_the_proxy_s_own_function():
    assert ssrf.is_public_address is egress_proxy.is_public_address
    tree = ast.parse(Path(ssrf.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "tessera_worker.egress_proxy"
        for alias in node.names
    }
    assert "is_public_address" in imported


def test_no_broker_module_defines_a_second_predicate():
    package = Path(tessera_mcp_broker.__file__).parent
    for path in package.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
        assert "is_public_address" not in names, path.name


# --- Address checks ----------------------------------------------------------------------------


@pytest.mark.parametrize("address", BLOCKED.values(), ids=BLOCKED)
def test_a_blocked_address_is_refused_and_never_dialed(address):
    network = LoopbackNetwork()
    transport = PinnedTransport(
        EgressAllowlist.parse(ALLOWLIST), resolver=Resolver([address]), network=network
    )
    assert not is_connectable_address(address)
    with pytest.raises(SsrfBlocked) as caught:
        run(_get(transport))
    assert caught.value.code == "ssrf_blocked"
    assert caught.value.request_sent is False
    assert network.dialed == []


@pytest.mark.parametrize(
    "addresses",
    [
        [PUBLIC_V4, "10.0.0.1"],
        ["10.0.0.1", PUBLIC_V4],
        [PUBLIC_V4, PUBLIC_V6, "::1"],
        [PUBLIC_V6, "::ffff:169.254.169.254"],
    ],
)
def test_one_private_address_among_public_ones_refuses_them_all(addresses):
    network = LoopbackNetwork()
    transport = PinnedTransport(
        EgressAllowlist.parse(ALLOWLIST), resolver=Resolver(addresses), network=network
    )
    with pytest.raises(SsrfBlocked):
        run(_get(transport))
    assert network.dialed == []


@pytest.mark.parametrize("address", [PUBLIC_V4, PUBLIC_V6, "8.8.8.8", "2001:4860:4860::8888"])
def test_a_public_address_is_dialed_exactly_and_tls_names_the_host(fake, address):
    fake.resolver = Resolver([address])

    async def scenario():
        async with fake, fake.client() as client:
            await client.capture_snapshot()

    run(scenario())
    assert set(fake.network.dialed) == {(address, 443)}
    # One resolution per connection: what was checked is what was dialed.
    assert fake.resolver.calls == [(HOST, 443)] * len(fake.network.dialed)
    assert set(fake.sni) == {HOST}
    assert {item.headers["host"] for item in fake.received} == {HOST}


def test_the_next_checked_address_is_tried_without_resolving_again(fake):
    # A second resolution would be refused, so success proves there was only one.
    fake.resolver = Resolver([PUBLIC_V6, PUBLIC_V4], ["127.0.0.1"])
    fake.network = LoopbackNetwork(dead=[PUBLIC_V6])

    async def scenario():
        async with fake:
            return (await _get(fake.transport())).status_code

    assert run(scenario()) == 200
    assert fake.network.dialed == [(PUBLIC_V6, 443), (PUBLIC_V4, 443)]
    assert len(fake.resolver.calls) == 1


def test_a_certificate_for_another_host_is_refused(fake):
    allowlist = EgressAllowlist.parse(["other.example.com:443"])

    async def scenario():
        async with fake:
            transport = fake.transport(allowlist)
            url = "https://other.example.com/mcp"
            async with fake.client(url=url, allowlist=allowlist, transport=transport) as client:
                await client.capture_snapshot()

    with pytest.raises(UpstreamUnavailable) as caught:
        run(scenario())
    assert caught.value.request_sent is False
    assert fake.received == []


# --- DNS rebinding -----------------------------------------------------------------------------


@pytest.mark.parametrize("second", ["127.0.0.1", "169.254.169.254", "fd00::1"])
def test_a_second_resolution_that_turns_private_is_refused(fake, second):
    fake.close_after_each = True  # So the session's next request resolves the name again.
    fake.resolver = Resolver([PUBLIC_V4], [second])

    async def scenario():
        async with fake, fake.client() as client:
            await client.capture_snapshot()

    with pytest.raises(SsrfBlocked) as caught:
        run(scenario())
    assert caught.value.code == "ssrf_blocked"
    assert len(fake.resolver.calls) == 2
    assert fake.network.dialed == [(PUBLIC_V4, 443)]
    assert fake.methods == ["initialize"]


def test_rebinding_just_before_the_call_is_refused_and_nothing_is_called(fake):
    # The server closes every connection, so the call itself needs a new resolution.
    fake.close_after_each = True
    capture = [[PUBLIC_V4]] * 3
    verify = [[PUBLIC_V4]] * 3
    fake.resolver = Resolver(*capture, *verify, ["10.0.0.1"])

    async def scenario():
        async with fake:
            pinned = await fake.capture()
            async with fake.client() as client:
                await client.call_tool(
                    pinned, ECHO, {"text": "hi"}, principal_kind="service_account"
                )

    with pytest.raises(SsrfBlocked) as caught:
        run(scenario())
    assert caught.value.request_sent is False
    assert fake.methods == ["initialize", "notifications/initialized", "tools/list"]
    assert set(fake.network.dialed) == {(PUBLIC_V4, 443)}


# --- Resolution and connection failures --------------------------------------------------------


def test_resolution_failures_are_typed():
    async def fails(_host, _port):
        raise OSError("no such host")

    async def empty(_host, _port):
        return []

    for resolver in (fails, empty):
        with pytest.raises(ResolveFailed):
            run(resolve_public(HOST, 443, resolver=resolver))
    assert run(resolve_public(HOST, 443, resolver=Resolver([PUBLIC_V4]))) == [PUBLIC_V4]


def test_a_dead_endpoint_is_connect_failed_after_trying_each_address():
    network = LoopbackNetwork()
    transport = PinnedTransport(
        EgressAllowlist.parse(ALLOWLIST),
        resolver=Resolver([PUBLIC_V4, PUBLIC_V6]),
        network=network,
    )
    with pytest.raises(ConnectFailed) as caught:
        run(_get(transport))
    assert caught.value.request_sent is False
    assert network.dialed == [(PUBLIC_V4, 443), (PUBLIC_V6, 443)]


@pytest.mark.parametrize("url", ["https://other.example.com/", f"http://{HOST}/"])
def test_the_transport_itself_refuses_a_destination_outside_its_allowlist(url):
    resolver, network = Resolver(), LoopbackNetwork()
    transport = PinnedTransport(
        EgressAllowlist.parse(ALLOWLIST), resolver=resolver, network=network
    )
    with pytest.raises(EndpointNotAllowlisted):
        run(_get(transport, url))
    assert resolver.calls == [] and network.dialed == []


# --- Redirects ---------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("target", [URL + "/next", "http://169.254.169.254/latest/meta-data/"])
def test_a_redirect_is_refused_and_not_followed(fake, status, target):
    fake.handlers["initialize"] = lambda _m: Reply(status, headers={"Location": target})

    async def scenario():
        async with fake, fake.client() as client:
            await client.capture_snapshot()

    with pytest.raises(RedirectRefused) as caught:
        run(scenario())
    assert caught.value.code == "redirect_refused"
    assert target not in str(caught.value.as_dict())
    assert fake.methods == ["initialize"]
    assert fake.network.dialed == [(PUBLIC_V4, 443)]


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_redirected_call_is_refused_as_sent_and_made_once(fake, status):
    fake.handlers["tools/call"] = lambda _m: Reply(status, headers={"Location": URL})

    async def scenario():
        async with fake:
            pinned = await fake.capture()
            async with fake.client() as client:
                await client.call_tool(
                    pinned, ECHO, {"text": "hi"}, principal_kind="service_account"
                )

    with pytest.raises(RedirectRefused) as caught:
        run(scenario())
    assert caught.value.request_sent is True
    assert fake.count("tools/call") == 1


def test_the_client_refuses_a_redirect_from_any_other_transport_too(fake):
    seen = []

    def answer(request):
        seen.append(request.url)
        return httpx.Response(302, headers={"Location": "https://other.example.com/"})

    async def scenario():
        async with fake.client(transport=httpx.MockTransport(answer)) as client:
            await client.capture_snapshot()

    with pytest.raises(RedirectRefused):
        run(scenario())
    assert len(seen) == 1


# --- Registration ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://mcp.example.com/mcp",
        "ftp://mcp.example.com/mcp",
        "//mcp.example.com/mcp",
        "https://127.0.0.1/mcp",
        "https://93.184.216.34/mcp",
        "https://[::1]/mcp",
        "https://[2606:2800:220:1::1]/mcp",
        "https://2130706433/mcp",
        "https://0x7f000001/mcp",
        "https://127.1/mcp",
        "https://0x7f.1/mcp",
        "https://localhost/mcp",
        "https://mcp.example.com:8443/mcp",
        "https://mcp.example.com:80/mcp",
        "https://mcp.example.com:/mcp",
        "https://mcp.example.com:99999/mcp",
        "https://user@mcp.example.com/mcp",
        "https://user:secret@mcp.example.com/mcp",
        "https://mcp.example.com@127.0.0.1/mcp",
        "https://mcp.example.com/mcp#part",
        "https://mcp.example.com/mcp#",
        "https://mcp.example.com\\@127.0.0.1/",
        "https://mcp.example.com./mcp",
        "https://mcp.example.com/a b",
        "https://mcp.example.com/a\r\nX: y",
        "https://mcp.ex\u0430mple.com/mcp",
        "https:///mcp",
        "https://mcp.example.com/" + "a" * 2048,
        "",
        None,
    ],
)
def test_an_unacceptable_endpoint_url_is_refused(url):
    with pytest.raises(InvalidEndpoint) as caught:
        ConnectorEndpoint.parse(url, ALLOWLIST)
    assert caught.value.code == "invalid_endpoint"


def test_an_acceptable_endpoint_is_normalised():
    endpoint = ConnectorEndpoint.parse("https://MCP.Example.com:443/mcp?v=1", ALLOWLIST)
    assert (endpoint.url, endpoint.host) == ("https://mcp.example.com/mcp?v=1", HOST)
    assert ConnectorEndpoint.parse("https://mcp.example.com", ALLOWLIST).url.endswith(".com/")


@pytest.mark.parametrize("host", ["other.example.com", "example.com", "a.mcp.example.com"])
def test_an_endpoint_outside_its_allowlist_is_refused(host):
    with pytest.raises(EndpointNotAllowlisted):
        ConnectorEndpoint.parse(f"https://{host}/", ALLOWLIST)


def test_an_allowlist_has_1_to_32_unique_entries():
    hosts = [f"h{number}.example.com:443" for number in range(33)]
    assert len(EgressAllowlist.parse(hosts[:32]).entries) == 32
    for refused in (hosts, [], [hosts[0], hosts[0].upper()]):
        with pytest.raises(InvalidEndpoint):
            EgressAllowlist.parse(refused)


@pytest.mark.parametrize(
    "entry",
    [
        "mcp.example.com",
        "mcp.example.com:80",
        "mcp.example.com:8443",
        "*.example.com:443",
        "10.0.0.1:443",
        "[::1]:443",
        "https://mcp.example.com:443",
        {"host": HOST},
        {"host": HOST, "port": "443"},
        {"host": HOST, "port": True},
        {"host": HOST, "port": 443, "path": "/"},
        443,
    ],
)
def test_a_malformed_allowlist_entry_is_refused(entry):
    with pytest.raises(InvalidEndpoint):
        EgressAllowlist.parse([entry])


def test_an_allowlist_is_a_list_and_its_digest_ignores_order():
    with pytest.raises(InvalidEndpoint):
        EgressAllowlist.parse("mcp.example.com:443")
    assert EgressAllowlist.parse(ALLOWLIST).entries == (AllowlistEntry(HOST, 443),)
    pair = ["b.example.com:443", {"host": "a.example.com", "port": 443}]
    assert allowlist_sha256(pair) == allowlist_sha256(pair[::-1])
    assert allowlist_sha256(pair) != allowlist_sha256(pair[:1])


# --- Proxy mode --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address", ["10.0.0.1:3128", "proxy.example.com:3128", "0.0.0.0:3128", "127.0.0.1:0", "x"]
)
def test_the_egress_proxy_must_be_on_loopback(address):
    with pytest.raises(InvalidEndpoint):
        LocalProxy.parse(address)


class _ScriptedProxy(httpcore.AsyncNetworkBackend, httpcore.AsyncNetworkStream):
    """A proxy that gives one fixed answer to CONNECT."""

    def __init__(self, answer: bytes) -> None:
        self.answer, self.written, self.dialed, self.closed = answer, b"", [], False

    async def connect_tcp(self, host, port, **_options):
        self.dialed.append((host, port))
        return self

    async def write(self, buffer, timeout=None):
        self.written += buffer

    async def read(self, max_bytes, timeout=None):
        answer, self.answer = self.answer, b""
        return answer

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize(
    ("answer", "refusal"),
    [
        (b"HTTP/1.1 403 Forbidden\r\n\r\n", EgressDenied),
        (b"HTTP/1.1 502 Bad Gateway\r\n\r\n", ConnectFailed),
        (b"not http\r\n\r\n", ConnectFailed),
        (b"HTTP/1.1 200 OK\r\n\r\nearly bytes", ConnectFailed),
        (b"", ConnectFailed),
    ],
)
def test_a_proxy_refusal_is_typed_and_nothing_is_resolved_locally(answer, refusal):
    proxy, resolver = _ScriptedProxy(answer), Resolver()
    transport = PinnedTransport(
        EgressAllowlist.parse(ALLOWLIST),
        proxy=LocalProxy.parse("127.0.0.1:3128"),
        resolver=resolver,
        network=proxy,
    )
    with pytest.raises(refusal) as caught:
        run(_get(transport))
    assert caught.value.request_sent is False
    assert proxy.dialed == [("127.0.0.1", 3128)]
    assert proxy.written.startswith(b"CONNECT mcp.example.com:443 HTTP/1.1\r\n")
    assert proxy.closed and resolver.calls == []


def test_a_session_works_through_a_connect_proxy(fake):
    targets = []

    async def tunnel(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        targets.append(head.split(b" ")[1])
        far_reader, far_writer = await asyncio.open_connection("127.0.0.1", fake.network.port)
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")

        async def copy(source, sink):
            try:
                while data := await source.read(65536):
                    sink.write(data)
                    await sink.drain()
            except OSError:
                pass
            finally:
                sink.close()

        await asyncio.gather(copy(reader, far_writer), copy(far_reader, writer))

    async def scenario():
        async with fake:
            server = await asyncio.start_server(tunnel, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            transport = fake.transport(
                proxy=LocalProxy("localhost", port), network=httpcore.AnyIOBackend()
            )
            async with fake.client(transport=transport) as client:
                await client.capture_snapshot()
            server.close()

    run(scenario())
    assert set(targets) == {b"mcp.example.com:443"}
    assert fake.count("tools/list") == 1
    assert fake.resolver.calls == []

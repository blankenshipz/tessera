"""Egress proxy transport faults: address fallback, half-close, one closing record per tunnel."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time
from contextlib import asynccontextmanager
from functools import partial

import pytest

from tessera_worker import egress_proxy
from tessera_worker.egress_proxy import EgressJournal, EgressProxy, summarize_journal

HOST = "api.example.org"


def entries(tmp_path):
    return [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]


def assert_one_closed_tunnel(tmp_path, reason="closed"):
    opened, closing = entries(tmp_path)
    assert (opened["decision"], opened["reason"]) == ("allow", "opened")
    assert (closing["decision"], closing["reason"]) == ("allow", reason)
    assert opened["tunnel"] == closing["tunnel"]
    assert set(opened) == set(closing)
    assert summarize_journal(tmp_path / "journal.jsonl")["connections_unclosed"] == 0
    return closing


async def until(condition, seconds=3.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(0.01)


@asynccontextmanager
async def running(tmp_path, upstream, *, addresses=("127.0.0.1",), cap=1_000_000, **kwargs):
    """A proxy in front of one loopback upstream: yields (proxy, proxy port, upstream port)."""
    server = await asyncio.start_server(upstream, "127.0.0.1", 0)
    upstream_port = server.sockets[0].getsockname()[1]
    journal = EgressJournal(tmp_path / "journal.jsonl")

    async def resolver(host, port):
        return list(addresses)

    options = {"is_public": lambda address: True, "idle_timeout": 5, **kwargs}
    proxy = EgressProxy([(HOST, upstream_port)], cap, journal, resolver=resolver, **options)
    front = await proxy.start("127.0.0.1", 0)
    try:
        yield proxy, front.sockets[0].getsockname()[1], upstream_port
    finally:
        front.close()
        server.close()
        await proxy.stop()
        journal.close()


async def connect(proxy_port, upstream_port):
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    writer.write(f"CONNECT {HOST}:{upstream_port} HTTP/1.1\r\n\r\n".encode())
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    return head, reader, writer


async def echo(reader, writer):
    while data := await reader.read(1024):
        writer.write(data)
        await writer.drain()
    writer.close()


def record_dials(monkeypatch, blackholed=()):
    """Record the proxy's upstream attempts; addresses in ``blackholed`` never answer."""
    dialled = []
    real = asyncio.open_connection

    async def open_connection(host, port, **kwargs):
        dialled.append(host)
        if host in blackholed:
            await asyncio.sleep(60)
        return await real(host, port, **kwargs)

    # The test client dials through the same function, so it appears here as 127.0.0.1 first.
    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    return dialled


# --- connecting -------------------------------------------------------------------------


@pytest.mark.parametrize("blackholed", [False, True])
def test_second_address_is_used_when_the_first_fails(tmp_path, monkeypatch, blackholed):
    monkeypatch.setattr(egress_proxy, "CONNECT_TIMEOUT_SECONDS", 0.6)
    monkeypatch.setattr(egress_proxy, "CONNECT_ATTEMPT_MIN_SECONDS", 0.05)
    first = "127.0.0.2"  # nothing listens there: refused, unless blackholed
    dialled = record_dials(monkeypatch, {first} if blackholed else set())

    async def scenario():
        async with running(tmp_path, echo, addresses=(first, "127.0.0.1")) as (_, port, up):
            head, reader, writer = await connect(port, up)
            assert head.startswith(b"HTTP/1.1 200")
            writer.write(b"hello")
            assert await reader.readexactly(5) == b"hello"
            writer.close()
            await until(lambda: len(entries(tmp_path)) == 2)

    asyncio.run(scenario())
    assert dialled[1:] == [first, "127.0.0.1"]
    assert_one_closed_tunnel(tmp_path)


def test_all_addresses_refused_is_one_connect_failed(tmp_path, monkeypatch):
    dialled = record_dials(monkeypatch)

    async def scenario():
        async with running(tmp_path, echo, addresses=("127.0.0.2", "127.0.0.3")) as (_, port, up):
            head, _, writer = await connect(port, up)
            writer.close()
            return head

    assert asyncio.run(scenario()).startswith(b"HTTP/1.1 502")
    assert dialled[1:] == ["127.0.0.2", "127.0.0.3"]
    assert [(e["decision"], e["reason"]) for e in entries(tmp_path)] == [("deny", "connect_failed")]


def test_blackholed_addresses_share_one_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(egress_proxy, "CONNECT_TIMEOUT_SECONDS", 0.4)
    monkeypatch.setattr(egress_proxy, "CONNECT_ATTEMPT_MIN_SECONDS", 0.05)
    addresses = tuple(f"127.0.0.{n}" for n in range(2, 7))
    record_dials(monkeypatch, set(addresses))

    async def scenario():
        async with running(tmp_path, echo, addresses=addresses) as (_, port, up):
            started = time.monotonic()
            head, _, writer = await connect(port, up)
            writer.close()
            return head, time.monotonic() - started

    head, seconds = asyncio.run(scenario())
    assert head.startswith(b"HTTP/1.1 502")
    assert 0.3 < seconds < 1.5  # five separate deadlines would take 2 s
    assert [e["reason"] for e in entries(tmp_path)] == ["connect_failed"]


def test_one_non_public_address_refuses_all_before_any_dial(tmp_path, monkeypatch):
    dialled = record_dials(monkeypatch)

    async def scenario():
        async with running(
            tmp_path,
            echo,
            addresses=("127.0.0.1", "10.0.0.5"),
            is_public=lambda address: address != "10.0.0.5",
        ) as (_, port, up):
            head, _, writer = await connect(port, up)
            writer.close()
            return head

    assert asyncio.run(scenario()).startswith(b"HTTP/1.1 403")
    assert dialled == ["127.0.0.1"]  # the test client only
    assert [e["reason"] for e in entries(tmp_path)] == ["non_public_address"]


# --- every admitted tunnel is closed and journaled ----------------------------------------


@pytest.mark.parametrize("fault", [ConnectionResetError, asyncio.CancelledError])
def test_failed_200_reply_closes_upstream_and_the_record(tmp_path, monkeypatch, fault):
    real_drain = asyncio.StreamWriter.drain
    real_write = asyncio.StreamWriter.write
    failing = set()

    def write(self, data):
        if data.startswith(b"HTTP/1.1 200"):
            failing.add(self)
        real_write(self, data)

    async def drain(self):
        if self in failing:
            raise fault
        await real_drain(self)

    monkeypatch.setattr(asyncio.StreamWriter, "write", write)
    monkeypatch.setattr(asyncio.StreamWriter, "drain", drain)

    async def scenario():
        upstream_ended = asyncio.Event()

        async def upstream(reader, writer):
            await reader.read()
            upstream_ended.set()
            writer.close()

        async with running(tmp_path, upstream) as (_, port, up):
            _, _, writer = await connect(port, up)
            await asyncio.wait_for(upstream_ended.wait(), 3)
            writer.close()

    asyncio.run(scenario())
    closing = assert_one_closed_tunnel(tmp_path)
    assert closing["bytes_up"] == closing["bytes_down"] == 0


def test_cancelled_handler_closes_upstream_and_the_record(tmp_path):
    async def scenario():
        upstream_ended = asyncio.Event()

        async def upstream(reader, writer):
            while data := await reader.read(1024):
                writer.write(data)
            upstream_ended.set()
            writer.close()

        async with running(tmp_path, upstream) as (proxy, port, up):
            _, reader, writer = await connect(port, up)
            writer.write(b"abc")
            assert await reader.readexactly(3) == b"abc"
            await proxy.stop()
            await asyncio.wait_for(upstream_ended.wait(), 3)
            writer.close()

    asyncio.run(scenario())
    closing = assert_one_closed_tunnel(tmp_path)
    assert closing["bytes_up"] == closing["bytes_down"] == 3


def test_sigterm_journals_the_close_of_an_open_tunnel(tmp_path, monkeypatch):
    """The served proxy closes its journal file only after open tunnels recorded their end."""

    async def scenario():
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        up = server.sockets[0].getsockname()[1]
        ports = []

        async def resolver(host, port):
            return ["127.0.0.1"]

        class Recorded(EgressProxy):
            async def start(self, host, port):
                front = await super().start(host, port)
                ports.append(front.sockets[0].getsockname()[1])
                return front

        monkeypatch.setattr(
            egress_proxy,
            "EgressProxy",
            partial(Recorded, resolver=resolver, is_public=lambda address: True),
        )
        config = tmp_path / "config.json"
        config.write_text(
            json.dumps({"destinations": [{"host": HOST, "port": up}], "max_egress_bytes": 1000})
        )
        serving = asyncio.ensure_future(
            egress_proxy._serve(str(config), None, str(tmp_path / "journal.jsonl"), "127.0.0.1:0")
        )
        await until(lambda: ports)
        _, reader, writer = await connect(ports[0], up)
        writer.write(b"abc")
        assert await reader.readexactly(3) == b"abc"
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(serving, 3)
        writer.close()
        server.close()

    asyncio.run(scenario())
    assert assert_one_closed_tunnel(tmp_path)["bytes_down"] == 3


# --- half-close, cap and idle -------------------------------------------------------------


def test_response_after_client_half_close_is_complete(tmp_path):
    body = b"r" * 300_000

    async def scenario():
        async def upstream(reader, writer):
            request = await reader.read()  # returns only once the half-close arrives
            assert request == b"request"
            await asyncio.sleep(0.05)
            writer.write(body)
            await writer.drain()
            writer.close()

        async with running(tmp_path, upstream) as (_, port, up):
            _, reader, writer = await connect(port, up)
            writer.write(b"request")
            writer.write_eof()
            received = await asyncio.wait_for(reader.read(), 5)
            writer.close()
            await until(lambda: len(entries(tmp_path)) == 2)
            return received

    assert asyncio.run(scenario()) == body
    closing = assert_one_closed_tunnel(tmp_path)
    assert (closing["bytes_up"], closing["bytes_down"]) == (7, len(body))


def test_upload_after_upstream_half_close_is_complete(tmp_path):
    async def scenario():
        uploaded = asyncio.get_running_loop().create_future()

        async def upstream(reader, writer):
            writer.write(b"early")
            writer.write_eof()
            uploaded.set_result(await reader.read())
            writer.close()

        async with running(tmp_path, upstream) as (_, port, up):
            _, reader, writer = await connect(port, up)
            assert await asyncio.wait_for(reader.read(), 3) == b"early"
            writer.write(b"u" * 100_000)
            writer.write_eof()
            received = await asyncio.wait_for(uploaded, 3)
            await until(lambda: len(entries(tmp_path)) == 2)
            writer.close()
            return received

    assert asyncio.run(scenario()) == b"u" * 100_000
    assert_one_closed_tunnel(tmp_path)


def test_half_closed_tunnel_with_a_silent_peer_ends_idle(tmp_path):
    async def scenario():
        release = asyncio.Event()

        async def upstream(reader, writer):
            await release.wait()  # never answers, never closes
            writer.close()

        async with running(tmp_path, upstream, idle_timeout=0.2) as (_, port, up):
            _, reader, writer = await connect(port, up)
            writer.write_eof()
            assert await asyncio.wait_for(reader.read(), 3) == b""
            writer.close()
            release.set()

    asyncio.run(scenario())
    assert_one_closed_tunnel(tmp_path, "idle")


def test_half_closed_tunnel_with_a_client_that_stops_reading_ends_idle(tmp_path):
    """The remaining direction is blocked on its sink, not on a read; idle still bounds it."""

    async def scenario():
        async def upstream(reader, writer):
            try:
                while True:
                    writer.write(b"x" * 65536)
                    await writer.drain()
            except OSError:
                writer.close()

        async with running(tmp_path, upstream, cap=1 << 40, idle_timeout=0.3) as (_, port, up):
            _, reader, writer = await connect(port, up)
            writer.write_eof()  # and never read: buffers fill up
            await until(lambda: len(entries(tmp_path)) == 2, 8)
            writer.transport.abort()

    asyncio.run(scenario())
    assert_one_closed_tunnel(tmp_path, "idle")


def test_cap_is_enforced_on_a_half_closed_tunnel(tmp_path):
    async def scenario():
        async def upstream(reader, writer):
            await reader.read()
            writer.write(b"x" * 100)
            await asyncio.sleep(0.05)
            writer.close()

        async with running(tmp_path, upstream, cap=10) as (_, port, up):
            _, reader, writer = await connect(port, up)
            writer.write(b"abc")
            writer.write_eof()
            received = await asyncio.wait_for(reader.read(), 3)
            writer.close()
            return received

    assert asyncio.run(scenario()) == b"x" * 7
    closing = assert_one_closed_tunnel(tmp_path, "cap")
    assert (closing["bytes_up"], closing["bytes_down"]) == (3, 7)

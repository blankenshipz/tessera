"""A server that accepts TCP and never completes the TLS handshake cannot hold a request.

Regression guard for the 2026-12-15 smoke question "could one handshake block past the
connection deadline?" (ADR 0329). Loopback only: a listener that accepts and then says nothing,
and one that trickles bytes of a handshake record so every single read succeeds in time. Both
must end at the connection's total deadline, tagged as a TLS timeout.
"""

from __future__ import annotations

import socket
import threading
import time

import pytest

from tessera_control import salad_http as wire
from tessera_control import salad_presend as presend

DEADLINE = 0.6
MARGIN = 1.5


class Listener:
    """Accepts one connection; ``trickle`` sends a handshake record header and then one byte
    every 50 ms without ever finishing the record."""

    def __init__(self, *, trickle):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, args=(trickle,), daemon=True)
        self.thread.start()

    def _serve(self, trickle):
        try:
            peer, _ = self.sock.accept()
        except OSError:
            return
        with peer:
            try:
                if trickle:
                    peer.sendall(b"\x16\x03\x03\x40\x00")  # handshake record, 16384 bytes to come
                while not self.stop.wait(0.05):
                    if trickle:
                        peer.sendall(b"\x00")
            except OSError:
                pass

    def close(self):
        self.stop.set()
        self.sock.close()
        self.thread.join(timeout=5)


@pytest.mark.parametrize("trickle", [False, True], ids=["silent", "trickling"])
def test_a_tls_hello_that_is_never_answered_ends_at_the_deadline(monkeypatch, trickle):
    listener = Listener(trickle=trickle)

    def connect(host, port, deadline):
        return socket.create_connection(("127.0.0.1", listener.port), timeout=2), "ipv4"

    monkeypatch.setattr(wire, "connect_within", connect)
    connection = wire.BoundedHTTPSConnection("provider.invalid", port=443, timeout=DEADLINE)
    began = time.monotonic()
    try:
        with pytest.raises(Exception) as raised:  # noqa: PT011 - the class varies by cut point
            connection.connect()
        elapsed = time.monotonic() - began
    finally:
        connection.close()
        listener.close()
    assert DEADLINE - 0.1 <= elapsed <= DEADLINE + MARGIN, elapsed
    error = raised.value
    assert getattr(error, "presend_stage", None) == "tls"
    assert getattr(error, "deadline_passed", None) is True
    assert presend.classify(error) == presend.TLS_TIMEOUT
    assert connection.sock is None  # nothing usable was left behind


def test_the_deadline_is_total_not_per_step(monkeypatch):
    # A connect that used most of the budget leaves the handshake only the rest.
    listener = Listener(trickle=True)

    def connect(host, port, deadline):
        time.sleep(DEADLINE * 0.75)
        return socket.create_connection(("127.0.0.1", listener.port), timeout=2), "ipv4"

    monkeypatch.setattr(wire, "connect_within", connect)
    connection = wire.BoundedHTTPSConnection("provider.invalid", port=443, timeout=DEADLINE)
    began = time.monotonic()
    try:
        with pytest.raises(Exception):  # noqa: B017, PT011 - the class varies by cut point
            connection.connect()
        elapsed = time.monotonic() - began
    finally:
        connection.close()
        listener.close()
    assert elapsed <= DEADLINE + MARGIN, elapsed


def test_a_connection_made_after_its_deadline_never_connects(monkeypatch):
    def connect(host, port, deadline):
        raise AssertionError("no connect after the deadline")

    monkeypatch.setattr(wire, "connect_within", connect)
    connection = wire.BoundedHTTPSConnection("provider.invalid", port=443, timeout=0.01)
    time.sleep(0.05)
    with pytest.raises(TimeoutError, match="connection_deadline"):
        connection.connect()

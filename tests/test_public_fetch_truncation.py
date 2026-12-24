"""Public downloads: a cut-off or broken transfer has its own closed error code."""

from __future__ import annotations

import hashlib
import http.client
import socket
import threading

import pytest

from tessera_worker import public_fetch as pf

DATA = b"weights-bytes" * 100
URL = "https://files.example.com/m.bin"
PIN = {
    "name": "m.bin",
    "url": URL,
    "sha256": hashlib.sha256(DATA).hexdigest(),
    "max_bytes": len(DATA) * 2,
}


def respond(headers, *chunks):
    """An opener with one answer; an exception among the chunks is raised at that point."""

    def body():
        for chunk in chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    return lambda url: (200, headers, body())


def failure(tmp_path, opener):
    with pytest.raises(pf.PublicFetchError) as caught:
        pf.fetch_public_files([PIN], dest=tmp_path, opener=opener)
    assert list(tmp_path.iterdir()) == []
    assert str(caught.value) == f"{caught.value.code}: files.example.com"
    return caught.value.code


@pytest.mark.parametrize("name", ["Content-Length", "content-length", "CONTENT-LENGTH"])
@pytest.mark.parametrize("body", [DATA[:-1], b"", DATA + b"x"])
def test_length_that_differs_from_the_declared_one_is_size_mismatch(tmp_path, name, body):
    assert failure(tmp_path, respond({name: str(len(DATA))}, body)) == "size_mismatch"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Content-Length": str(len(DATA)), "Content-Encoding": "gzip"},
        {"Content-Length": str(len(DATA)), "Transfer-Encoding": "chunked"},
        {"Content-Length": "-5"},
        {"Content-Length": "many"},
        {"Content-Length": "\u00b2"},  # a latin-1 digit that int() refuses
        {"Content-Length": "9" * 5000},
    ],
)
def test_without_a_comparable_length_the_digest_decides(tmp_path, headers):
    assert failure(tmp_path / "bad", respond(headers, DATA[:-1])) == "digest_mismatch"
    rows = pf.fetch_public_files([PIN], dest=tmp_path / "good", opener=respond(headers, DATA))
    assert rows[0]["bytes"] == len(DATA)


def test_wrong_content_of_the_declared_length_is_digest_mismatch(tmp_path):
    opener = respond({"Content-Length": str(len(DATA))}, b"x" * len(DATA))
    assert failure(tmp_path, opener) == "digest_mismatch"


def test_complete_download_succeeds(tmp_path):
    opener = respond({"Content-Length": str(len(DATA))}, DATA[:500], DATA[500:])
    assert pf.fetch_public_files([PIN], dest=tmp_path, opener=opener)[0]["bytes"] == len(DATA)
    assert (tmp_path / "m.bin").read_bytes() == DATA


FAULTS = [
    http.client.IncompleteRead(b"partial"),
    http.client.BadStatusLine("garbage"),
    ConnectionResetError("reset"),
    TimeoutError("timed out"),
]


@pytest.mark.parametrize("fault", FAULTS, ids=lambda fault: type(fault).__name__)
def test_fault_while_streaming_is_io_error(tmp_path, fault):
    assert failure(tmp_path, respond({}, DATA[:500], fault)) == "io_error"


@pytest.mark.parametrize("fault", FAULTS, ids=lambda fault: type(fault).__name__)
def test_fault_while_opening_is_io_error(tmp_path, fault):
    def opener(url):
        raise fault

    assert failure(tmp_path, opener) == "io_error"


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b"Content-Length: %d\r\n\r\n" % len(DATA) + DATA[:700], "size_mismatch"),
        (b"Transfer-Encoding: chunked\r\n\r\n%x\r\n" % len(DATA) + DATA[:700], "io_error"),
    ],
    ids=["length", "chunked"],
)
def test_real_http_responses_cut_off_by_the_server(tmp_path, raw, code):
    """The same faults as http.client itself reports them, over a loopback socket."""
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def serve():
            connection, _ = listener.accept()
            with connection:
                connection.recv(65536)
                connection.sendall(b"HTTP/1.1 200 OK\r\n" + raw)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        plain = f"http://127.0.0.1:{listener.getsockname()[1]}/m.bin"
        assert failure(tmp_path, lambda url: pf.http_open(plain)) == code
        thread.join(5)

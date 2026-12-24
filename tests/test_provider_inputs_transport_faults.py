"""Provider input pulls: sanitized transport faults and a small bounded retry."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from http.client import BadStatusLine, IncompleteRead
from urllib.error import HTTPError, URLError

import pytest

from tessera_worker import provider_inputs
from tessera_worker.inputs import InputIntegrityError
from tessera_worker.provider_inputs import ProviderInputError, fetch_snapshot, main

ORIGIN = "https://control.test"
TICKET = "secret-ticket-value-0123"
MANIFEST, CHUNK0, CHUNK1 = (
    "/provider-inputs/manifest",
    "/provider-inputs/chunks/0",
    "/provider-inputs/chunks/1",
)
FILES = {"a.txt": b"first file", "b.txt": b"second file"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def snapshot_bodies():
    """(digest, path -> JSON body) of a two-file, two-chunk snapshot."""
    manifest = {
        "root": "inputs",
        "entries": [
            {
                "relative_path": path,
                "size": len(data),
                "sha256": sha(data),
                "provenance": "imported_unverified",
                "classification": "unclassified",
            }
            for path, data in FILES.items()
        ],
        "exclusions": [],
        "total_bytes": sum(map(len, FILES.values())),
    }
    digest = sha(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())
    index = [
        {"seq": seq, "relative_path": path, "offset": 0, "size": len(data), "sha256": sha(data)}
        for seq, (path, data) in enumerate(FILES.items())
    ]
    bodies = {
        MANIFEST: {
            "snapshot_id": "snap",
            "digest": digest,
            "manifest": manifest,
            "delivery": "chunked",
            "chunks": index,
        }
    }
    for item, data in zip(index, FILES.values(), strict=True):
        bodies[f"/provider-inputs/chunks/{item['seq']}"] = {
            "snapshot_id": "snap",
            **item,
            "content_base64": base64.b64encode(data).decode(),
        }
    return digest, bodies


DIGEST, BODIES = snapshot_bodies()


class Response:
    def __init__(self, body=b"", *, status=200, headers=None, fault=None, close_fault=None):
        self.status = status
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self.body, self.fault, self.close_fault = body, fault, close_fault

    def read(self, limit=-1):
        if self.fault is not None:
            raise self.fault
        return self.body[:limit]

    def close(self):
        if self.close_fault is not None:
            raise self.close_fault


class Control:
    """Serves the snapshot; ``script[path]`` holds outcomes used up before the real answer."""

    def __init__(self, script=None):
        self.script = {path: list(outcomes) for path, outcomes in (script or {}).items()}
        self.calls = []

    def __call__(self, request, timeout):
        path = request.full_url.removeprefix(ORIGIN)
        self.calls.append(path)
        outcomes = self.script.get(path)
        if outcomes:
            outcome = outcomes.pop(0)
            if isinstance(outcome, int):
                raise HTTPError(request.full_url, outcome, TICKET, {}, io.BytesIO(b"{}"))
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return Response(json.dumps(BODIES[path]).encode())


@pytest.fixture
def parent(tmp_path):
    path = tmp_path / "stage"
    path.mkdir(mode=0o700)
    return path


def fetch(control, parent, sleeps=None):
    return fetch_snapshot(
        ORIGIN,
        TICKET,
        parent,
        expected_snapshot_digest=DIGEST,
        opener=control,
        sleep=(sleeps if sleeps is not None else []).append,
    )


def assert_sanitized(error):
    assert TICKET not in str(error) and "control.test" not in str(error)
    # A printed traceback shows no underlying error, whose text could name the ticket or URL.
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__


def transient(kind):
    return {
        "incomplete": lambda: Response(fault=IncompleteRead(TICKET.encode())),
        "reset": lambda: Response(fault=ConnectionResetError(TICKET)),
        "read_timeout": lambda: Response(fault=TimeoutError(TICKET)),
        "eof": lambda: Response(fault=EOFError(TICKET)),
        "cut_off": lambda: Response(b'{"snapshot_id"', headers={"Content-Length": "500"}),
        "connect": lambda: URLError(TICKET),
        "bad_status_line": lambda: BadStatusLine(TICKET),
        "http_500": lambda: 500,
        "http_503": lambda: 503,
        "status_502": lambda: Response(status=502),
    }[kind]()


TRANSIENT = [
    "incomplete", "reset", "read_timeout", "eof", "cut_off", "connect", "bad_status_line",
    "http_500", "http_503", "status_502",
]  # fmt: skip


@pytest.mark.parametrize("kind", TRANSIENT)
def test_transient_chunk_fault_is_retried_and_the_tree_is_kept(parent, kind):
    control, sleeps = Control({CHUNK1: [transient(kind)]}), []
    snapshot = fetch(control, parent, sleeps)
    assert {p.name: p.read_bytes() for p in snapshot.directory.iterdir()} == FILES
    assert control.calls == [MANIFEST, CHUNK0, CHUNK1, CHUNK1]
    assert sleeps == [0.1]


@pytest.mark.parametrize("kind", TRANSIENT)
def test_retries_are_bounded_and_the_last_fault_is_sanitized(parent, kind):
    control = Control({CHUNK0: [transient(kind) for _ in range(10)]})
    sleeps = []
    with pytest.raises(ProviderInputError) as caught:
        fetch(control, parent, sleeps)
    assert_sanitized(caught.value)
    assert control.calls == [MANIFEST, CHUNK0, CHUNK0, CHUNK0]
    assert sleeps == [0.1, 0.3]
    assert list(parent.iterdir()) == []


def test_transient_manifest_fault_is_retried(parent):
    control = Control({MANIFEST: [transient("reset"), 503]})
    assert fetch(control, parent).file_count == 2
    assert control.calls == [MANIFEST] * 3 + [CHUNK0, CHUNK1]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 429])
def test_refusals_are_final(parent, status):
    control, sleeps = Control({CHUNK1: [status]}), []
    with pytest.raises(ProviderInputError, match=f"HTTP {status}") as caught:
        fetch(control, parent, sleeps)
    assert_sanitized(caught.value)
    assert control.calls == [MANIFEST, CHUNK0, CHUNK1] and sleeps == []
    assert list(parent.iterdir()) == []


def tampered():
    body = {**BODIES[CHUNK1], "content_base64": base64.b64encode(b"SECOND FILE").decode()}
    return Response(json.dumps(body).encode())


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (tampered, "checksum"),
        (lambda: Response(b"{not json"), "not valid JSON"),
        (lambda: Response(b"[]"), "malformed"),
        (lambda: Response(b"x" * (provider_inputs.MAX_CHUNK_RESPONSE_BYTES + 1)), "byte bound"),
        (lambda: Response(b"{}", headers={"Content-Type": "text/html"}), "unexpected"),
        (lambda: Response(fault=ValueError(TICKET)), "could not be read"),
        (lambda: ValueError(TICKET), "could not be reached"),
    ],
    ids=["digest", "json", "shape", "oversize", "type", "read_value_error", "open_value_error"],
)
def test_integrity_and_format_failures_are_not_retried(parent, outcome, message):
    control, sleeps = Control({CHUNK1: [outcome()]}), []
    with pytest.raises(InputIntegrityError, match=message) as caught:
        fetch(control, parent, sleeps)
    assert TICKET not in str(caught.value)
    assert control.calls == [MANIFEST, CHUNK0, CHUNK1] and sleeps == []
    assert list(parent.iterdir()) == []


def test_malformed_ticket_is_refused_without_a_request(parent):
    control = Control()
    with pytest.raises(ProviderInputError, match="ticket is malformed"):
        fetch_snapshot(
            ORIGIN, "bad ticket", parent, expected_snapshot_digest=DIGEST, opener=control
        )
    assert control.calls == []


def test_get_itself_makes_one_attempt_and_a_close_fault_changes_nothing():
    """External callers of ``_get`` keep their own retry accounting."""
    control = Control({CHUNK0: [transient("reset")]})
    with pytest.raises(ProviderInputError):
        provider_inputs._get(control, ORIGIN, CHUNK0, TICKET, 1000)
    assert control.calls == [CHUNK0]
    closing = Control({CHUNK0: [Response(b"{}", close_fault=ConnectionResetError(TICKET))]})
    assert provider_inputs._get(closing, ORIGIN, CHUNK0, TICKET, 1000) == {}


@pytest.mark.parametrize("kind", ["incomplete", "reset", "read_timeout"])
def test_main_reports_a_read_fault_in_one_sanitized_line(
    tmp_path, parent, monkeypatch, capsys, kind
):
    token = tmp_path / "token"
    token.touch(mode=0o600)
    token.write_text(TICKET)
    control = Control({CHUNK0: [transient(kind) for _ in range(3)]})
    monkeypatch.setattr(provider_inputs, "_default_open", control)
    monkeypatch.setattr(provider_inputs, "RETRY_DELAYS_SECONDS", (0, 0))
    arguments = ["--origin", ORIGIN, "--token-file", str(token)]
    assert main([*arguments, "--parent", str(parent), "--expected-digest", DIGEST]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "provider input fetch failed: Control input response was interrupted.\n"
    )
    assert list(parent.iterdir()) == []

"""`tessera campaign fetch-outputs` (ADR 0301): three-way hash check, no partial files."""

from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tessera_control import cli

A = b"alpha output bytes\n"
B = b'{"score": 1}\n'


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _world():
    """A synthetic control: two released outputs in one manifest, plus a second stage."""
    return {
        "outputs": [
            _row("prep", "out/a.txt", A, "mf_1"),
            _row("score", "result.json", B, "mf_2"),
        ],
        "truncated": False,
        "manifests": {
            "mf_1": [
                {"id": "art_a", "relative_path": "out/a.txt", "sha256": _sha(A), "size": len(A)}
            ],
            "mf_2": [
                {"id": "art_b", "relative_path": "result.json", "sha256": _sha(B), "size": 13}
            ],
        },
        "content": {"art_a": A, "art_b": B},
        "header": {},
        "calls": [],
    }


def _row(stage, name, content, manifest_id, released=True):
    return {
        "stage_key": stage,
        "name": name,
        "sha256": _sha(content),
        "size_bytes": len(content),
        "manifest_id": manifest_id,
        "custody_released": released,
        "attempt_id": "att_" + stage,
    }


class FakeTransport:
    world: dict = {}

    def __init__(self, origin, authorization):
        self.authorization = authorization

    def __call__(self, method, path, body=None, key=None):
        world = FakeTransport.world
        world["calls"].append((method, path))
        assert method == "GET" and body is None and key is None
        if path == "/campaigns/cmp_1/outputs":
            return 200, {"outputs": world["outputs"], "truncated": world["truncated"]}
        if path.endswith("/released"):
            manifest_id = path.split("/")[2]
            if manifest_id not in world["manifests"]:
                return 404, {"detail": "not found"}
            return 200, {
                "manifest": {"id": manifest_id, "artifacts": world["manifests"][manifest_id]}
            }
        return 404, None

    def fetch_bytes(self, path):
        world = FakeTransport.world
        world["calls"].append(("GET", path))
        assert path.endswith("/content")
        artifact = path.split("/")[4]
        content = world["content"][artifact]
        return 200, world["header"].get(artifact, _sha(content)), content


@pytest.fixture(autouse=True)
def world():
    FakeTransport.world = _world()
    return FakeTransport.world


@pytest.fixture
def owner_header(tmp_path):
    path = tmp_path / "owner.header"
    path.write_text("Authorization: Bearer synthetic-owner\n")
    path.chmod(0o600)
    return path


def _run(owner_header, out, *extra, transport=FakeTransport):
    argv = [
        "campaign",
        "fetch-outputs",
        "--campaign-id",
        "cmp_1",
        "--out",
        str(out),
        "--owner-header",
        str(owner_header),
        *extra,
    ]
    return cli.run_campaign(cli.parser().parse_args(argv), transport)


def _files(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_fetches_every_output_and_writes_a_manifest(tmp_path, owner_header, world, capsys):
    out = tmp_path / "out"
    assert _run(owner_header, out) == 0
    assert (out / "prep/out/a.txt").read_bytes() == A
    assert (out / "score/result.json").read_bytes() == B
    manifest = json.loads((out / "fetch-manifest.json").read_text())
    assert manifest["files"] == [
        {"path": "prep/out/a.txt", "sha256": _sha(A), "size": len(A)},
        {"path": "score/result.json", "sha256": _sha(B), "size": len(B)},
    ]
    assert _files(out) == ["fetch-manifest.json", "prep/out/a.txt", "score/result.json"]
    assert json.loads(capsys.readouterr().out)["files"] == 2
    # Read-only: only GETs, never /preview.
    assert all(method == "GET" and "/preview" not in path for method, path in world["calls"])
    # A second run over the same directory is a no-op success.
    assert _run(owner_header, out) == 0


def test_stage_filter_fetches_one_stage(tmp_path, owner_header):
    out = tmp_path / "out"
    assert _run(owner_header, out, "--stage", "score") == 0
    assert _files(out) == ["fetch-manifest.json", "score/result.json"]


@pytest.mark.parametrize("which", ["row", "manifest", "header", "bytes"])
def test_any_hash_mismatch_fails_with_no_files(tmp_path, owner_header, world, capsys, which):
    if which == "row":
        world["outputs"][1]["sha256"] = "0" * 64
    elif which == "manifest":
        world["manifests"]["mf_2"][0]["sha256"] = "0" * 64
    elif which == "header":
        world["header"]["art_b"] = "0" * 64
    else:
        world["content"]["art_b"] = b'{"score": 2}\n'
    out = tmp_path / "out"
    assert _run(owner_header, out) == 1
    assert "error" in json.loads(capsys.readouterr().err)
    assert _files(out) == []  # the first, valid file was never renamed into place


def test_unreleased_output_fails_before_any_content_read(tmp_path, owner_header, world):
    world["outputs"][0]["custody_released"] = False
    out = tmp_path / "out"
    assert _run(owner_header, out) == 1
    assert _files(out) == []
    assert not any(path.endswith("/content") for _m, path in world["calls"])


@pytest.mark.parametrize("cap", ["truncated", "rows"])
def test_listing_at_row_cap_fails(tmp_path, owner_header, world, cap):
    if cap == "truncated":
        world["truncated"] = True
    else:
        world["outputs"] = [world["outputs"][0]] * 1000
    out = tmp_path / "out"
    assert _run(owner_header, out) == 1
    assert _files(out) == []


def test_refuses_to_overwrite_a_different_existing_file(tmp_path, owner_header):
    out = tmp_path / "out"
    (out / "score").mkdir(parents=True)
    (out / "score/result.json").write_bytes(b"local edits\n")
    assert _run(owner_header, out) == 1
    assert (out / "score/result.json").read_bytes() == b"local edits\n"
    assert _files(out) == ["score/result.json"]


def test_a_link_failure_after_one_link_removes_only_what_this_run_linked(
    tmp_path, owner_header, monkeypatch, capsys
):
    """ADR 0301: the second link meets a file that appeared meanwhile; the first target this run
    linked is removed again and the file that appeared is left alone."""
    from tessera_control import campaign_fetch_outputs

    real_link = campaign_fetch_outputs.os.link
    calls = []

    def link(source, target):
        calls.append(target)
        if len(calls) == 2:
            with open(target, "wb") as stream:
                stream.write(b"appeared\n")
            raise FileExistsError(target)
        return real_link(source, target)

    monkeypatch.setattr(campaign_fetch_outputs.os, "link", link)
    out = tmp_path / "out"
    assert _run(owner_header, out) == 1
    assert "appeared" in json.loads(capsys.readouterr().err)["error"]
    assert len(calls) == 2
    assert _files(out) == ["score/result.json"]
    assert (out / "score/result.json").read_bytes() == b"appeared\n"
    assert not (out / "prep").exists()  # the run's own directory went with its file


def test_a_manifest_write_failure_removes_linked_files_but_keeps_existing_ones(
    tmp_path, owner_header, monkeypatch
):
    from tessera_control import campaign_fetch_outputs

    out = tmp_path / "out"
    (out / "prep/out").mkdir(parents=True)
    (out / "prep/out/a.txt").write_bytes(A)  # identical and pre-existing: never removed

    def replace(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(campaign_fetch_outputs.os, "replace", replace)
    assert _run(owner_header, out) == 1
    assert _files(out) == ["prep/out/a.txt"]  # the linked result and every temporary are gone
    assert (out / "prep/out/a.txt").read_bytes() == A
    assert not (out / "score").exists()


@pytest.mark.parametrize("name", ["../escape", "/abs", "a/../../b", "a\\b", ""])
def test_unsafe_names_are_refused(tmp_path, owner_header, world, name):
    world["outputs"][0]["name"] = name
    out = tmp_path / "out"
    assert _run(owner_header, out) == 1
    assert _files(tmp_path / "out") == []


def test_real_transport_reads_bytes_and_header(tmp_path, owner_header):
    """The real CLI transport over a loopback fake control server."""
    world = FakeTransport.world

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802
            world["calls"].append(("GET", self.path))
            assert self.headers["Authorization"] == "Bearer synthetic-owner"
            if self.path.endswith("/content"):
                artifact = self.path.split("/")[4]
                body, headers = (
                    world["content"][artifact],
                    {
                        "Content-Type": "application/octet-stream",
                        "X-Tessera-Artifact-Sha256": _sha(world["content"][artifact]),
                    },
                )
            else:
                status, payload = FakeTransport(None, None)("GET", self.path, None, None)
                world["calls"].pop()
                body, headers = json.dumps(payload).encode(), {"Content-Type": "application/json"}
            self.send_response(200)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        out = tmp_path / "out"
        url = f"http://127.0.0.1:{server.server_address[1]}"
        assert _run(owner_header, out, "--control-url", url, transport=None) == 0
    finally:
        server.shutdown()
        server.server_close()
    assert (out / "prep/out/a.txt").read_bytes() == A
    assert not any("/preview" in path for _m, path in world["calls"])

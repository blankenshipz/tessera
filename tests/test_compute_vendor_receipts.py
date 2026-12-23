"""The receipt chain and its file sink."""

from __future__ import annotations

import json
import os
import stat

import pytest

from tessera_control import compute_vendor_receipts as receipts

TOKEN = "0" * 32


def receipt(previous=None, **changes):
    values = {
        "kind": "observe",
        "evidence_class": "synthetic",
        "vendor_id": "fake",
        "adapter_version": "1",
        "manifest_digest": "m" * 64,
        "token": TOKEN,
        "attempt_ref": "attempt",
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": "2026-01-01T00:00:01Z",
        "previous_digest": previous,
        **changes,
    }
    return receipts.VendorReceipt(**values)


def fill(sink, count=3):
    for _ in range(count):
        sink.append(receipt(sink.last_digest(TOKEN)))


@pytest.fixture
def directory(tmp_path):
    path = tmp_path / "receipts"
    path.mkdir(mode=0o700)
    return path


def test_the_digest_is_stable_and_covers_the_body():
    assert receipt().digest == receipt().digest
    assert receipt().digest != receipt(attempt_ref="other").digest


@pytest.mark.parametrize(
    "change", [{"kind": "guess"}, {"evidence_class": "real"}, {"token": "../x"}, {"schema": "v0"}]
)
def test_a_malformed_receipt_is_refused(change):
    with pytest.raises(receipts.ReceiptError):
        receipt(**change)


def test_a_receipt_keeps_its_own_copy():
    observation = {"state": "running", "nested": {"a": 1}}
    one = receipt(observation=observation)
    digest = one.digest
    observation["nested"]["a"] = 2
    assert one.digest == digest


def test_the_file_sink(directory):
    sink = receipts.FileReceiptSink(directory)
    assert sink.last_digest(TOKEN) is None
    fill(sink)
    path = directory / f"{TOKEN}.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    lines = path.read_text().splitlines()
    assert receipts.verify_chain(lines) == 3
    assert json.loads(lines[-1])["digest"] == sink.last_digest(TOKEN)
    # Another process continues the same chain.
    fill(receipts.FileReceiptSink(directory), 1)
    assert receipts.verify_chain(path.read_text().splitlines()) == 4


def test_a_new_directory_is_private(tmp_path):
    receipts.FileReceiptSink(tmp_path / "new")
    assert stat.S_IMODE((tmp_path / "new").stat().st_mode) == 0o700


def test_directory_refusals(tmp_path, directory):
    link = tmp_path / "link"
    link.symlink_to(directory)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    for path in (link, shared, "relative", tmp_path / "missing" / "deep", f"{directory}/../x"):
        with pytest.raises(receipts.ReceiptError):
            receipts.FileReceiptSink(path)


@pytest.mark.parametrize("make", [receipts.MemoryReceiptSink, receipts.FileReceiptSink])
def test_a_receipt_must_follow_the_chain(make, directory):
    sink = make() if make is receipts.MemoryReceiptSink else make(directory)
    fill(sink, 1)
    for wrong in (None, "0" * 64):
        with pytest.raises(receipts.ReceiptError, match="follow"):
            sink.append(receipt(wrong))


@pytest.mark.parametrize(
    "damage",
    [
        lambda text: text[:-10],  # a torn write
        lambda text: text + "garbage\n",
        lambda text: text.replace('"observe"', '"launch"'),
        lambda text: text + "{}\n",
        lambda text: text + "\n",
    ],
)
def test_a_corrupt_tail_is_refused(directory, damage):
    sink = receipts.FileReceiptSink(directory)
    fill(sink, 2)
    last = sink.last_digest(TOKEN)
    path = directory / f"{TOKEN}.jsonl"
    path.write_text(damage(path.read_text()))
    before = path.read_bytes()
    with pytest.raises(receipts.ReceiptError):
        sink.append(receipt(last))
    assert path.read_bytes() == before


def test_a_replaced_file_is_refused(directory, tmp_path):
    sink = receipts.FileReceiptSink(directory)
    path = directory / f"{TOKEN}.jsonl"
    target = tmp_path / "target"
    target.write_text("")
    target.chmod(0o600)
    path.symlink_to(target)
    with pytest.raises(receipts.ReceiptError):
        sink.append(receipt())
    path.unlink()
    os.link(target, path)
    with pytest.raises(receipts.ReceiptError):
        sink.append(receipt())
    path.unlink()
    path.write_text("")
    path.chmod(0o644)
    with pytest.raises(receipts.ReceiptError):
        sink.append(receipt())


def test_verify_chain_finds_a_break():
    sink = receipts.MemoryReceiptSink()
    fill(sink)
    lines = sink.lines(TOKEN)
    assert receipts.verify_chain(lines) == 3 and receipts.verify_chain([]) == 0
    for broken in (lines[1:], [lines[0], lines[2]], [lines[1], lines[0]], [*lines, "x"], ["[]"]):
        with pytest.raises(ValueError):
            receipts.verify_chain(broken)
